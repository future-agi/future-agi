import copy
import hashlib
import json
import math
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import structlog
from django.conf import settings
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet, TextField
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Cast
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status as drf_status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
from agentic_eval.core.embeddings.serving_client import (
    SERVING_UNAVAILABLE_MESSAGE,
    serving_available,
)
from agentic_eval.core.utils.reasoning_capabilities import ReasoningEffortLevel
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalSetupError,
    CodeEvalUserScriptError,
)
from agentic_eval.core_evals.run_prompt.litellm_models import (
    MissingProviderKeyError,
    UnavailableModelError,
)
from evaluations.engine.instance import resolve_pass_threshold
from model_hub.constants import (
    EVAL_PLAYGROUND_CURL_CODE,
    EVAL_PLAYGROUND_JS_CODE,
    EVAL_PLAYGROUND_PYTHON_CODE,
    SDK_API_KEY_PLACEHOLDER,
    SDK_SECRET_KEY_PLACEHOLDER,
)
from model_hub.models.choices import EvalOutputType, EvalTemplateType
from model_hub.models.develop_dataset import SourceChoices
from model_hub.models.evals_metric import (
    EvalSettings,
    EvalTemplate,
    Feedback,
    OwnerChoices,
    UserEvalMetric,
)
from model_hub.models.run_prompt import PromptEvalConfig
from model_hub.selectors.eval_list_charts import read_eval_list_charts
from model_hub.selectors.eval_usage import (
    EvalUsageReadCompleteness,
    EvalUsageReadError,
    eval_usage_snapshot_is_stale,
    read_eval_usage,
)
from model_hub.selectors.feedback import resolve_feedback_edit_contexts
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    CellErrorLocalizerResponseSerializer,
    CompositeEvalAdhocExecuteRequestSerializer,
    CompositeEvalCreateRequestSerializer,
    CompositeEvalCreateResponseSerializer,
    CompositeEvalDetailResponseSerializer,
    CompositeEvalExecuteRequestSerializer,
    CompositeEvalExecuteResponseSerializer,
    CompositeEvalUpdateRequestSerializer,
    DuplicateEvalTemplateResponseSerializer,
    EvalApiLogRowQuerySerializer,
    EvalApiLogRowResponseSerializer,
    EvalApiLogTableQuerySerializer,
    EvalApiLogTableResponseSerializer,
    EvalCodeSnippetResponseSerializer,
    EvalExecutionResponseSerializer,
    EvalFeedbackListResponseSerializer,
    EvalMetricQuerySerializer,
    EvalMetricRequestSerializer,
    EvalMetricResponseSerializer,
    EvalPlaygroundFeedbackResponseSerializer,
    EvalTemplateBulkDeleteRequestSerializer,
    EvalTemplateBulkDeleteResponseSerializer,
    EvalTemplateChoicesInspector,
    EvalTemplateCreateResponseSerializer,
    EvalTemplateCreateV2RequestSerializer,
    EvalTemplateDetailResponseSerializer,
    EvalTemplateListChartsRequestSerializer,
    EvalTemplateListChartsResponseSerializer,
    EvalTemplateListResponseSerializer,
    EvalTemplateNamesRequestSerializer,
    EvalTemplateNamesResponseSerializer,
    EvalTemplateUpdateResponseSerializer,
    EvalTemplateUpdateV2RequestSerializer,
    EvalTemplateVersionCreateRequestSerializer,
    EvalTemplateVersionListResponseSerializer,
    EvalTemplateVersionResponseSerializer,
    EvalTemplateVersionRestoreResponseSerializer,
    EvaluatorDocumentSerializer,
    EvaluatorExportResponseSerializer,
    EvalUsageQuerySerializer,
    EvalUsageStatsResponseResultSerializer,
    EvalUsageStatsResponseSerializer,
    GroundTruthDataResponseSerializer,
    GroundTruthDeleteResponseSerializer,
    GroundTruthEmbedResponseSerializer,
    GroundTruthListResponseSerializer,
    GroundTruthSetupRequestSerializer,
    GroundTruthSetupResponseSerializer,
    GroundTruthStatusResponseSerializer,
    GroundTruthUploadRequestSerializer,
    GroundTruthUploadResponseSerializer,
    LegacyEvalTemplatesRequestSerializer,
    LegacyEvalTemplatesResponseSerializer,
    LegacyEvalTemplateUpdateResponseSerializer,
    ModelHubEmptyRequestSerializer,
    ModelHubErrorResponseSerializer,
    ModelHubStringResultResponseSerializer,
)
from model_hub.serializers.develop_dataset import (
    EvalPlayGroundFeedbackSerializer,
)
from model_hub.serializers.eval_list import EvalListRequestSerializer
from model_hub.serializers.eval_runner import (
    DeleteEvalTemplateSerializer,
    DuplicateEvalTemplateSerializer,
    EvalPlayGroundSerializer,
    TestEvalTemplateSerializer,
    UpdateColumnConfigSerializer,
    UpdateEvalTemplateSerializer,
)
from model_hub.services import (
    composite_versions,
    eval_template_audit,
    eval_test_mapping,
)
from model_hub.services.composite_versions import (
    CompositeVersionNotRestorable,
    _resolve_child_pinned_versions,
    _truncate_utf16,
    _validate_child_matches_axis,
)
from model_hub.services.eval_criteria_prompt import (
    declared_llm_input,
    llm_context_error,
    sync_prompt_from_criteria,
)
from model_hub.services.eval_log_source_navigation import (
    MAX_SOURCE_PROJECTS,
    SourceNavigation,
    readable_source_project_ids,
    readable_source_projects,
    resolve_eval_log_source_navigation,
)
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    counts_as_differing,
    differing_graded_fields,
    resolve_version_model,
    resolved_snapshot_values,
    version_check_records,
)
from model_hub.services.eval_template_as_of import (
    apply_version_to_template as _apply_version_snapshot_to_template,
)
from model_hub.services.eval_template_audit import (
    audit_eval_template_change,
    content_sha256,
)
from model_hub.utils.api_log_config import parse_api_log_config
from model_hub.utils.eval_input_validation import EvalConfigError
from model_hub.utils.eval_playground_call_context import (
    build_eval_playground_scenario_context,
)
from model_hub.utils.eval_playground_span_context import (
    TraceSpansUnavailable,
    read_trace_context_evidence,
    read_trace_spans,
    session_context_for_run,
    span_for_run,
    span_recordings_withheld,
    trace_context_for_run,
)
from model_hub.utils.eval_playground_span_context import (
    build_span_context as _build_span_context,
)
from model_hub.utils.eval_usage_queries import get_all_usage_templates
from model_hub.utils.evals import prepare_user_eval_config
from model_hub.utils.function_eval_params import (
    has_function_params_schema,
    normalize_eval_runtime_config,
)
from model_hub.utils.judge_instructions import with_instructions
from model_hub.utils.remote_address import (
    config_for_reader,
    reads_full_addresses,
    shortened_config,
)
from model_hub.utils.scoring import determine_pass_fail
from model_hub.utils.unsaved_eval_definition import (
    UNSAVED_DEFINITION_KEY,
    UnsavedDefinitionError,
    unsaved_eval_template,
)
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace_filter,
)
from model_hub.views.utils.evals import (
    EVALUATION_FAILED_REASON,
    PLAYGROUND_CALL_ID_LOG_KEY,
    failed_evaluation_reason,
    run_eval_func,
    run_eval_func_task,
)
from sdk.serializers.contracts import SDKEvaluationDenialResponseSerializer
from simulate.utils.recording_visibility import normalised_text, recording_url_key
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import get_current_workspace
from tfc.telemetry import wrap_for_thread
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode, build_error_envelope
from tfc.utils.base_viewset import (
    no_workspace_q,
    reads_every_workspace,
    withholds_workspace_rows,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.evaluation_denials import EvaluationDenied
from tfc.utils.functions import calculate_eval_average
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.safe_traceback import sanitized_exception_traceback
from tracer.models.custom_eval_config import CustomEvalConfig, InlineEval, ModelChoices
from tracer.models.external_eval_config import ExternalEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.services.clickhouse.client import is_clickhouse_enabled
from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    BoundedDateTimeRange,
)
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.services.exact_aggregation_cache import (
    mark_refresh_failed,
    publish_exact_snapshot,
    read_exact_snapshot,
    read_or_schedule_exact_snapshot,
)
from tracer.utils.sdk_urls import sdk_api_url, sdk_base_url_export

logger = structlog.get_logger(__name__)

try:
    from ee.usage.models.usage import APICallLog
except ImportError:
    APICallLog = None


# The call metadata the eval playground hands the judge: the keys the run grader
# puts in front of it as call context (simulate.temporal.activities.xl
# ``_build_transcript_data``), less the simulator's own prompt, which the
# playground keeps out of the eval. Nothing else is passed on, so provider
# fields, recording artifacts and connection settings stay out of its input.
PLAYGROUND_CALL_METADATA_KEYS = ("agent_description", "language", "initial_message")


def playground_call_metadata(
    call_metadata: Any, execution_metadata: Any = None
) -> dict:
    """The allow-listed part of a call's metadata, for the playground judge.

    A large run stores its repeated prompts once on the run and only names them
    on each call, so the agent's description is read as the run grader reads it.
    """
    if not isinstance(call_metadata, dict):
        return {}
    from simulate.services.call_metadata_prompts import resolve_call_metadata_prompt

    kept = {
        key: call_metadata[key]
        for key in PLAYGROUND_CALL_METADATA_KEYS
        if key in call_metadata
    }
    if "agent_description" not in kept:
        description = resolve_call_metadata_prompt(
            call_metadata, "agent_description", execution_metadata=execution_metadata
        )
        if description is not None:
            kept["agent_description"] = description
    return kept


def _is_recording_key(key: Any) -> bool:
    """Whether a key of a call's provider data or metadata names a recording."""
    from simulate.utils.recording_sources import RECORDING_URL_FIELDS

    name = str(key)
    return name in RECORDING_URL_FIELDS or "recording" in name.lower()


def call_recording_urls(call_execution: Any) -> set[str]:
    """Every recording URL a simulation call holds.

    The call's own recording fields, and any URL held under a recording key
    of its provider data (``<provider>.recording``, ``recordings``,
    ``artifact.recording``, ``recordingUrl`` ...) or its metadata (hosted and
    ALK recording artifacts, stereo recording URLs), including JSON objects or
    lists stored as strings. Non-empty strings only.
    """
    from simulate.utils.recording_visibility import (
        _MAX_TEXT_DEPTH,
        _UNPARSABLE,
        _URL_IN_TEXT,
        _parsed_json_text,
    )

    urls = {
        url.strip()
        for url in (
            getattr(call_execution, "recording_url", None),
            getattr(call_execution, "stereo_recording_url", None),
        )
        if isinstance(url, str) and url.strip()
    }
    stack: list[tuple[Any, bool, int]] = [
        (getattr(call_execution, "provider_call_data", None), False, 0),
        (getattr(call_execution, "call_metadata", None), False, 0),
    ]
    while stack:
        item, under_recording, depth = stack.pop()
        if isinstance(item, str):
            parsed = _parsed_json_text(item) if depth < _MAX_TEXT_DEPTH else _UNPARSABLE
            if parsed is _UNPARSABLE:
                if under_recording:
                    urls.update(
                        url.strip() for url in _URL_IN_TEXT.findall(item) if url.strip()
                    )
            elif parsed is not None:
                stack.append((parsed, under_recording, depth + 1))
            elif under_recording and "://" in item and item.strip():
                urls.add(item.strip())
        elif isinstance(item, dict):
            for key, child in item.items():
                stack.append((child, under_recording or _is_recording_key(key), depth))
        elif isinstance(item, (list, tuple)):
            stack.extend((child, under_recording, depth) for child in item)
    return urls


def _strings_in(value: Any):
    """Every string in a request payload, dict keys included."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(key for key in item if isinstance(key, str))
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


# How recording URLs are normalised and recognised is shared with the read
# paths that withhold them (``simulate.utils.recording_visibility``), so a
# URL the playground refuses is the same URL a read path leaves out.
_normalised_text = normalised_text
_recording_url_key = recording_url_key


def payload_holds_any(payload: Any, urls: set[str]) -> bool:
    """Whether any string in ``payload`` holds one of ``urls``.

    Both sides are normalised first (``_normalised_text``), and a URL is
    looked for by its host and path (``_recording_url_key``), so a
    re-encoded, escaped, re-cased or re-queried copy of it is found too.
    """
    keys = {
        _recording_url_key(url) for url in urls if isinstance(url, str) and url.strip()
    }
    keys.discard("")
    if not keys:
        return False
    for text in _strings_in(payload):
        normalised = _normalised_text(text)
        if any(key in normalised for key in keys):
            return True
    return False


CALL_UNAVAILABLE_MESSAGE = "The selected simulation call is unavailable."


@dataclass
class PlaygroundCall:
    """A simulation call as the eval playground hands it to the judge."""

    context: dict
    recording_urls: set[str]
    artifact_level: str | None
    keeps_recordings: bool
    call_execution: Any = None


def named_call_id(call_id: Any, call_context: Any) -> str | None:
    """The simulation call an eval playground request names, if any.

    ``call_id`` when sent; otherwise the ``id`` of the request's
    ``call_context``, which is how a call detail sent whole names its call.
    """
    if call_id:
        return str(call_id)
    if isinstance(call_context, dict):
        context_id = call_context.get("id")
        if context_id is not None and str(context_id).strip():
            return str(context_id).strip()
    return None


def load_playground_call(request, org, call_id, run_test_id=None):
    """The call context the eval playground builds for a simulation call.

    The call is looked up in the request's organization and workspace, and
    in its run test when the request names one. Returns a ``PlaygroundCall``,
    or ``None`` when no such call is found or it cannot be read (an id that is
    not a call id included). The recording is offered only where the run's
    environment keeps one, and the call's metadata is reduced to
    ``PLAYGROUND_CALL_METADATA_KEYS``. A context the caller sent is never
    used in its place.
    """
    try:
        from simulate.models.test_execution import CallExecution, CallTranscript
        from simulate.services.harness_evals import (
            harness_artifact_level,
            recordings_kept,
        )
        from simulate.utils.recording_visibility import _bounded_lookup
        from simulate.utils.speaker_roles import SpeakerRoleResolver
        from simulate.views.scoping import run_test_workspace_filter

        calls = CallExecution.objects.filter(
            run_test_workspace_filter(request, "test_execution__run_test"),
            id=call_id,
            test_execution__run_test__organization=org,
            test_execution__run_test__deleted=False,
            test_execution__deleted=False,
            deleted=False,
        )
        if run_test_id is not None:
            calls = calls.filter(test_execution__run_test_id=run_test_id)
        call = calls.select_related("test_execution__run_test").first()
        if call is None:
            return None

        # Filter out system prompt and normalise speaker labels via the
        # resolver so the simulator persona never reaches the eval.
        provider = SpeakerRoleResolver.detect_provider(call.provider_call_data)
        is_outbound = SpeakerRoleResolver.detect_is_outbound(call)
        transcript_rows = CallTranscript.objects.filter(
            call_execution_id=call.id,
            speaker_role__in=SpeakerRoleResolver.get_conversational_roles(),
        ).order_by("start_time_ms")[:200]
        # The recording is offered only where the run's environment keeps one.
        # The level is read under the recording lookups' own statement timeout.
        with _bounded_lookup():
            artifact_level = harness_artifact_level(call.test_execution.run_test_id)
        keeps_recordings = recordings_kept(artifact_level)
        context = {
            "id": str(call.id),
            "status": call.status,
            "call_type": call.call_type,
            "simulation_call_type": call.simulation_call_type,
            "phone_number": call.phone_number,
            "started_at": str(call.started_at) if call.started_at else None,
            "ended_at": str(call.ended_at) if call.ended_at else None,
            "duration_seconds": call.duration_seconds,
            **({"recording_url": call.recording_url} if keeps_recordings else {}),
            "call_summary": call.call_summary,
            "ended_reason": call.ended_reason,
            "overall_score": (
                float(call.overall_score) if call.overall_score is not None else None
            ),
            "error_message": call.error_message,
            "message_count": call.message_count,
            "response_time_ms": call.response_time_ms,
            "call_metadata": playground_call_metadata(
                call.call_metadata, call.test_execution.execution_metadata
            ),
            "analysis_data": call.analysis_data or {},
            "evaluation_data": call.evaluation_data or {},
            "eval_outputs": call.eval_outputs or {},
            "logs_summary": call.logs_summary,
            "scenario": build_eval_playground_scenario_context(call),
            "transcript": [
                {
                    "speaker": SpeakerRoleResolver.get_eval_role_label(
                        row.speaker_role,
                        provider=provider,
                        is_outbound=is_outbound,
                    ),
                    "content": row.content,
                    "start_ms": row.start_time_ms,
                }
                for row in transcript_rows
            ],
        }
        return PlaygroundCall(
            context=context,
            recording_urls=call_recording_urls(call),
            artifact_level=artifact_level,
            keeps_recordings=keeps_recordings,
            call_execution=call,
        )
    except Exception as exc:  # noqa: BLE001 - any failure leaves the call unavailable
        logger.warning(
            "playground_call_unavailable",
            call_id=str(call_id),
            error_type=type(exc).__name__,
        )
        return None


def playground_recording_refusal(call, judge_inputs: Any) -> str | None:
    """Why ``judge_inputs`` may not be handed to the judge, or ``None``.

    ``judge_inputs`` are the final values the judge would be given. Where the
    named call's environment keeps no recordings, inputs that hold any
    recording of the call are refused, in the run grader's wording.
    """
    if call is None or call.keeps_recordings:
        return None
    if not payload_holds_any(judge_inputs, call.recording_urls):
        return None
    return (
        "This evaluation's inputs include the call recording, which this "
        f"environment's artifact level ({call.artifact_level}) does not keep."
    )


def logged_run_recording_refusal(
    request, org, log_config: Any, feedback: Any = None
) -> str | None:
    """Why a logged eval playground run may not be used again, or ``None``.

    A run on a simulation call logs the call's id
    (``PLAYGROUND_CALL_ID_LOG_KEY``). Its logged config, the inputs a
    recalculate runs again and the feedback example is built from included,
    and the ``feedback`` sent with it are checked against that call as a new
    playground run is (``playground_recording_refusal``): refused only where
    they hold one of the call's recordings and its run keeps none.

    A call the caller can no longer open as a playground call (deleted since,
    or in another workspace of the organization) is checked the same way
    through ``_out_of_scope_call_refusal``: refused as unavailable only on a
    match at a level that keeps no recordings, otherwise allowed. A log that
    names no call, or a call that is not in the organization at all, is not
    checked: nothing ties it to a recording.
    """
    if not isinstance(log_config, dict):
        return None
    call_id = log_config.get(PLAYGROUND_CALL_ID_LOG_KEY)
    if not call_id:
        return None
    inputs = {"log": log_config, "feedback": feedback}
    call = load_playground_call(request, org, str(call_id))
    if call is None:
        return _out_of_scope_call_refusal(org, str(call_id), inputs)
    return playground_recording_refusal(call, inputs)


def _out_of_scope_call_refusal(org, call_id: str, inputs: Any) -> str | None:
    """``logged_run_recording_refusal`` for a call outside the caller's scope.

    The call is looked up in ``org`` only, through the plain manager, so a
    deleted call or one in another workspace is found. Where its run keeps
    no recordings and ``inputs`` hold one of the call's recordings, the run
    is refused as unavailable; any other case, a call not found included,
    is allowed.
    """
    from simulate.models.test_execution import CallExecution
    from simulate.services.harness_evals import harness_artifact_level, recordings_kept
    from simulate.utils.recording_visibility import _bounded_lookup

    try:
        call_uuid = uuid.UUID(str(call_id))
    except (TypeError, ValueError, AttributeError):
        # An id that is not a call id names no call. Any other failure below
        # reaches the view's handler rather than letting the run through.
        return None
    call = (
        CallExecution._base_manager.filter(
            id=call_uuid, test_execution__run_test__organization=org
        )
        .select_related("test_execution")
        .first()
    )
    if call is None:
        return None
    # Read under the recording lookups' own statement timeout.
    with _bounded_lookup():
        artifact_level = harness_artifact_level(call.test_execution.run_test_id)
    if recordings_kept(artifact_level):
        return None
    if not payload_holds_any(inputs, call_recording_urls(call)):
        return None
    return CALL_UNAVAILABLE_MESSAGE


def playground_call_context_for_run(call, call_context: Any) -> Any:
    """The final ``call_context`` handed to the judge.

    Where the named call's run keeps no recordings, every URL is left out of
    the whole context (``without_urls``), however it was built: by
    ``load_playground_call``, or for a hosted harness call by
    ``call_context_for``, whose transcript, tool calls and world records
    may quote one. The context keeps its type, so a hosted harness call's
    context is still read as one. Where the run keeps its recordings, the
    context is returned as it is.

    Where no call is named, the context is the caller's own, of any type, and
    no environment can be read for it, so every URL is left out of it too.
    ``without_urls`` leaves out an entry whose key holds a URL; should a URL
    still be left in what it serves, the context is not handed over at all
    (``None``).
    """
    from common.utils.data_injection import HostedCallContext
    from simulate.utils.recording_visibility import without_urls

    if call is None:
        served = without_urls(call_context)
        if any("://" in _normalised_text(text) for text in _strings_in(served)):
            return None
        return served
    if call.keeps_recordings or not isinstance(call_context, dict):
        return call_context
    served = without_urls(call_context)
    if isinstance(call_context, HostedCallContext):
        return HostedCallContext(served)
    return served


def without_call_context_urls(run_input: Any) -> Any:
    """A run's ``mapping`` or ``config`` with no URL in a ``call_context`` sent
    in it, for a run that names no call.

    ``run_eval_func`` hands the judge a mapping's ``call_context``, and with an
    empty mapping the config's, and writes both to the usage log, the config's
    own ``mapping`` included. A ``call_context`` sent there names no call, so
    each is served as ``playground_call_context_for_run`` serves one sent with
    no call id, and left out where that serves none. The dict passed in is not
    modified, and is returned as it is where it holds no ``call_context``.
    """
    if not isinstance(run_input, dict):
        return run_input
    served = run_input
    if run_input.get("call_context") is not None:
        served = dict(run_input)
        context = playground_call_context_for_run(None, served.pop("call_context"))
        if context is not None:
            served["call_context"] = context
    nested = run_input.get("mapping")
    if isinstance(nested, dict) and nested.get("call_context") is not None:
        served = {**served, "mapping": without_call_context_urls(nested)}
    return served


def composite_call_context(request, org, req, child_links) -> tuple[Any, str | None]:
    """The call context a composite playground run hands its children.

    Returns ``(call_context, refusal)``. A ``call_context`` whose ``id`` names
    a simulation call in the request's organization and workspace is
    replaced by the context the single playground builds for that call, and
    the run is refused where its final inputs hold a recording the call's
    environment does not keep; otherwise the context is handed on as
    ``playground_call_context_for_run`` serves it. An ``id`` that names no
    such call is refused as unavailable rather than passed on. A context
    with no ``id`` names no call and is passed on with no URL in it
    (``playground_call_context_for_run``).
    """
    call_id = named_call_id(None, req.call_context)
    if call_id is None:
        return playground_call_context_for_run(None, req.call_context), None
    call = load_playground_call(request, org, call_id)
    if call is None:
        return None, CALL_UNAVAILABLE_MESSAGE
    refusal = playground_recording_refusal(
        call,
        {
            "mapping": req.mapping,
            "config": req.config,
            # Each child runs with its link config laid over ``config``.
            "child_configs": [getattr(link, "config", None) for link in child_links],
            "input_data_types": req.input_data_types,
            "row_context": req.row_context,
            "span_context": req.span_context,
            "trace_context": req.trace_context,
            "session_context": req.session_context,
            "call_context": call.context,
        },
    )
    if refusal:
        return None, refusal
    return playground_call_context_for_run(call, call.context), None


def composite_run_inputs(req, child_links) -> tuple[Any, Any]:
    """The ``mapping`` and ``config`` a composite playground run hands its
    children.

    Where the run's ``call_context`` names no call, a ``call_context`` sent in
    the mapping, the config or a child's link config (laid over the config for
    that child) is served with no URL in it (``without_call_context_urls``);
    the links are changed in memory only. Where a call is named they are
    handed on as sent, and the run is refused where they hold a recording its
    environment does not keep (``composite_call_context``).
    """
    if named_call_id(None, req.call_context) is not None:
        return req.mapping, req.config
    for link in child_links:
        link.config = without_call_context_urls(link.config)
    mapping = without_call_context_urls(req.mapping)
    return mapping, without_call_context_urls(req.config)


def apply_filters(row_data, filters):
    filtered_data = row_data

    for filter_item in filters:
        try:
            column_id = filter_item.get("column_id")
            filter_config = filter_item.get("filter_config", {})

            if not column_id or not filter_config:
                continue

            filter_type = filter_config.get("filter_type")
            filter_op = filter_config.get("filter_op")
            filter_value = filter_config.get("filter_value")

            if filter_value is None and filter_op not in ("is_null", "is_not_null"):
                continue

            def cell_value(row, column_id=column_id):
                cell = row.get(column_id)
                if cell is None:
                    return None
                value = cell.get("cell_value") if isinstance(cell, dict) else cell
                if isinstance(value, dict) and "output" in value:
                    return value["output"]
                return value

            def is_empty(value):
                return value is None or value == ""

            if filter_op in ("is_null", "is_not_null"):
                filtered_data = [
                    row
                    for row in filtered_data
                    if (
                        is_empty(cell_value(row))
                        if filter_op == "is_null"
                        else not is_empty(cell_value(row))
                    )
                ]
                continue

            if filter_type == "text":
                if filter_op in ("in", "not_in"):
                    if not isinstance(filter_value, list):
                        raise ValueError("in/not_in filters require a list value")
                    filter_values = {str(value).lower() for value in filter_value}
                else:
                    filter_value = str(filter_value).lower()
                    filter_values = set()
                text_ops = {
                    "contains": lambda x, fv=filter_value: fv in x.lower(),
                    "not_contains": lambda x, fv=filter_value: fv not in x.lower(),
                    "equals": lambda x, fv=filter_value: x.lower() == fv,
                    "not_equals": lambda x, fv=filter_value: x.lower() != fv,
                    "starts_with": lambda x, fv=filter_value: x.lower().startswith(fv),
                    "ends_with": lambda x, fv=filter_value: x.lower().endswith(fv),
                    "in": lambda x, fv=filter_values: x.lower() in fv,
                    "not_in": lambda x, fv=filter_values: x.lower() not in fv,
                }

                if filter_op not in text_ops:
                    message = (
                        "Invalid filter operation. \
                        Allowed operations are: "
                        + ", ".join(text_ops.keys())
                    )
                    raise ValueError(message)

                result = []

                for row in filtered_data:
                    value = cell_value(row)
                    if value is None:
                        continue

                    if not isinstance(value, str):
                        value = str(value)

                    if text_ops[filter_op](value):
                        result.append(row)

                filtered_data = result

            elif filter_type == "number":
                operator_map = {
                    "greater_than": lambda x, y: x > y,
                    "less_than": lambda x, y: x < y,
                    "equals": lambda x, y: x == y,
                    "not_equals": lambda x, y: x != y,
                    "greater_than_or_equal": lambda x, y: x >= y,
                    "less_than_or_equal": lambda x, y: x <= y,
                    "between": lambda x, y: y[0] <= x <= y[1],
                    "not_between": lambda x, y: x < y[0] or x > y[1],
                }
                result = []
                if filter_op in operator_map:
                    if not isinstance(filter_value, float) and not isinstance(
                        filter_value, list
                    ):
                        filter_value = float(filter_value)

                    for row in filtered_data:
                        value = cell_value(row)
                        if value is None:
                            continue

                        if not isinstance(value, float):
                            value = float(value)

                        value = round(value * 100, 2)

                        if operator_map[filter_op](value, filter_value):
                            result.append(row)

                filtered_data = result

            elif filter_type == "boolean":
                result = []
                if filter_op not in ("equals", "not_equals"):
                    raise ValueError(
                        "Invalid filter operation. Allowed operations are: equals, not_equals, is_null, is_not_null"
                    )
                desired = str(filter_value).lower()
                if desired not in ["true", "false", "passed", "failed"]:
                    raise ValueError(
                        "Invalid filter value. Allowed values are: true, false"
                    )

                for row in filtered_data:
                    value = cell_value(row)
                    if value is None:
                        continue

                    if not isinstance(value, str):
                        value = str(value)

                    value = value.lower()

                    matches = (
                        (desired == "true" or desired == "passed")
                        and (value == "true" or value == "passed")
                    ) or (
                        (desired == "false" or desired == "failed")
                        and (value == "false" or value == "failed")
                    )
                    if (filter_op == "equals" and matches) or (
                        filter_op == "not_equals" and not matches
                    ):
                        result.append(row)

                filtered_data = result

            elif filter_type == "datetime":

                def parse_value(value):
                    if isinstance(value, datetime):
                        return value
                    if isinstance(value, str):
                        return parse_datetime(value) or parse_datetime(
                            value.replace("Z", "+00:00")
                        )
                    return None

                if filter_op in ("between", "not_between"):
                    if not isinstance(filter_value, list) or len(filter_value) != 2:
                        raise ValueError(
                            "between/not_between filters require two values"
                        )
                    lower, upper = (
                        parse_value(filter_value[0]),
                        parse_value(filter_value[1]),
                    )
                    if lower is None or upper is None:
                        raise ValueError("Invalid datetime filter value")
                else:
                    parsed_filter_value = parse_value(filter_value)
                    if parsed_filter_value is None:
                        raise ValueError("Invalid datetime filter value")

                result = []
                for row in filtered_data:
                    value = parse_value(cell_value(row))
                    if value is None:
                        continue
                    if filter_op == "equals":
                        matches = value == parsed_filter_value
                    elif filter_op == "not_equals":
                        matches = value != parsed_filter_value
                    elif filter_op == "greater_than":
                        matches = value > parsed_filter_value
                    elif filter_op == "greater_than_or_equal":
                        matches = value >= parsed_filter_value
                    elif filter_op == "less_than":
                        matches = value < parsed_filter_value
                    elif filter_op == "less_than_or_equal":
                        matches = value <= parsed_filter_value
                    elif filter_op == "between":
                        matches = lower <= value <= upper
                    elif filter_op == "not_between":
                        matches = value < lower or value > upper
                    else:
                        raise ValueError(f"Invalid filter operation: {filter_op}")
                    if matches:
                        result.append(row)
                filtered_data = result

            else:
                message = (
                    "Invalid filter type. "
                    "Allowed types are: text, number, boolean, datetime"
                )
                raise ValueError(message)

        except Exception as e:
            logger.error(f"error in filter : {e}")
            raise e

    return filtered_data


EVAL_METRIC_REQUEST_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
EVAL_METRIC_MAX_WINDOW_DAYS = settings.EVAL_METRIC_MAX_WINDOW_DAYS
EVAL_METRIC_MAX_BUCKETS = EVAL_METRIC_MAX_WINDOW_DAYS + 1
EVAL_METRIC_MAX_CHOICE_SCORES = settings.EVAL_METRIC_MAX_CHOICE_SCORES
EVAL_METRIC_CHOICE_LABEL_MAX_UTF8_BYTES = (
    settings.EVAL_METRIC_CHOICE_LABEL_MAX_UTF8_BYTES
)
EVAL_METRIC_NUMERIC_TEXT_MAX_CHARS = settings.EVAL_METRIC_NUMERIC_TEXT_MAX_CHARS
EVAL_METRIC_ABS_SCORE_LIMIT = settings.EVAL_METRIC_ABS_SCORE_LIMIT
EVAL_METRIC_BUCKET_DEADLINE_CHECK_INTERVAL = (
    settings.EVAL_METRIC_BUCKET_DEADLINE_CHECK_INTERVAL
)
_EVAL_METRIC_ABS_SCORE_LIMIT_DECIMAL = Decimal(EVAL_METRIC_ABS_SCORE_LIMIT)
_EVAL_METRIC_MAX_INTEGER_DIGITS = len(str(EVAL_METRIC_ABS_SCORE_LIMIT))
_EVAL_METRIC_MAX_FRACTION_DIGITS = max(
    1,
    EVAL_METRIC_NUMERIC_TEXT_MAX_CHARS - _EVAL_METRIC_MAX_INTEGER_DIGITS - 2,
)
_EVAL_METRIC_NUMERIC_RE = (
    rf"^[+-]?([0-9]{{1,{_EVAL_METRIC_MAX_INTEGER_DIGITS}}}"
    rf"([.][0-9]{{0,{_EVAL_METRIC_MAX_FRACTION_DIGITS}}})?"
    rf"|[.][0-9]{{1,{_EVAL_METRIC_MAX_FRACTION_DIGITS}}})$"
)

EVAL_LOG_REQUEST_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
EVAL_LOG_MAX_PAGE_SIZE = settings.INTERACTIVE_READ_DEFAULT_MAX_PAGE_SIZE
EVAL_LOG_MAX_OFFSET = settings.EVAL_LOG_MAX_OFFSET
EVAL_LOG_MAX_SEARCH_LENGTH = settings.EVAL_LOG_MAX_SEARCH_LENGTH
EVAL_LOG_MAX_SEARCH_COLUMNS = settings.EVAL_LOG_MAX_SEARCH_COLUMNS
EVAL_LOG_MAX_SORT_COLUMNS = settings.EVAL_LOG_MAX_SORT_COLUMNS
EVAL_LOG_MAX_COLUMNS = settings.EVAL_LOG_MAX_COLUMNS
EVAL_LOG_COLUMN_NAME_MAX_CHARS = settings.EVAL_LOG_COLUMN_NAME_MAX_CHARS
EVAL_LOG_REQUIRED_KEYS_LIMIT = settings.EVAL_LOG_REQUIRED_KEYS_LIMIT
EVAL_LOG_ROW_DEADLINE_CHECK_INTERVAL = settings.EVAL_LOG_ROW_DEADLINE_CHECK_INTERVAL
EVAL_LOG_COLUMN_DEADLINE_CHECK_INTERVAL = (
    settings.EVAL_LOG_COLUMN_DEADLINE_CHECK_INTERVAL
)


class EvalLogScopeError(ValueError):
    """An eval-log table request cannot be served as one finite DB page."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


class EvalLogReadUnavailable(RuntimeError):
    """A complete bounded eval-log table page could not be returned."""


class EvalMetricScopeError(ValueError):
    """A public eval-metric request cannot fit the finite read contract."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


class EvalMetricReadUnavailable(RuntimeError):
    """The bounded database read could not return a complete result."""


def _resolve_eval_metric_window(filters: list[dict[str, Any]]) -> BoundedDateTimeRange:
    """Resolve one exact, finite APICallLog ``created_at`` window."""

    for filter_item in filters:
        if filter_item.get("column_id") != "created_at":
            raise EvalMetricScopeError(
                "Evaluation metrics only support created_at filters.",
                code="eval_metric_filter_unsupported",
            )
        filter_config = filter_item.get("filter_config") or {}
        if filter_config.get("filter_type") != "datetime":
            raise EvalMetricScopeError(
                "Evaluation metric created_at filters must use datetime values.",
                code="eval_metric_filter_unsupported",
            )

    try:
        window = BaseQueryBuilder.analyze_bounded_datetime_filters(
            filters,
            strict=True,
        )
    except ValueError as exc:
        raise EvalMetricScopeError(
            "The evaluation metric time filter is invalid.",
            code="eval_metric_filter_invalid",
        ) from exc

    if window.end - window.start > timedelta(days=EVAL_METRIC_MAX_WINDOW_DAYS):
        raise EvalMetricScopeError(
            "Evaluation metrics support a maximum time range of "
            f"{EVAL_METRIC_MAX_WINDOW_DAYS} days.",
            code="eval_metric_window_too_wide",
        )
    return window


def _normalize_eval_metric_output_type(eval_template) -> tuple[str, str]:
    config = eval_template.config if isinstance(eval_template.config, dict) else {}
    raw_output_type = str(config.get("output") or "").strip()
    normalized_output_type = raw_output_type.casefold().replace("_", " ")
    snapshot_type = str(
        getattr(eval_template, "output_type_normalized", None) or ""
    ).casefold()

    if normalized_output_type in {"pass/fail", "pass fail"} or snapshot_type == (
        "pass_fail"
    ):
        return "pass_fail", raw_output_type or "Pass/Fail"
    if normalized_output_type in {"score", "numeric", "percentage"} or (
        snapshot_type == "percentage"
    ):
        return "score", raw_output_type or "score"
    if normalized_output_type in {"choices", "reason", "deterministic"} or (
        snapshot_type == "deterministic"
    ):
        return "choice", raw_output_type or "choices"
    raise EvalMetricScopeError(
        "This evaluation output type does not support aggregate metrics.",
        code="eval_metric_output_unsupported",
    )


def _eval_metric_choice_score_map(eval_template) -> dict[str, float]:
    config = eval_template.config if isinstance(eval_template.config, dict) else {}
    raw_scores = getattr(eval_template, "choice_scores", None)
    score_map: dict[str, float] = {}

    if isinstance(raw_scores, dict) and raw_scores:
        items = raw_scores.items()
    else:
        choices_map = config.get("choices_map")
        if not isinstance(choices_map, dict):
            return score_map
        legacy_score = {"pass": 1.0, "neutral": 0.5, "fail": 0.0}
        items = (
            (label, legacy_score.get(str(value).casefold(), 0.0))
            for label, value in choices_map.items()
        )

    for label, raw_score in items:
        if len(score_map) >= EVAL_METRIC_MAX_CHOICE_SCORES:
            raise EvalMetricScopeError(
                "Evaluation metrics support at most "
                f"{EVAL_METRIC_MAX_CHOICE_SCORES} configured choices.",
                code="eval_metric_scope_too_wide",
            )
        label_text = str(label)
        if (
            not label_text
            or len(label_text.encode("utf-8")) > EVAL_METRIC_CHOICE_LABEL_MAX_UTF8_BYTES
        ):
            raise EvalMetricScopeError(
                "Evaluation choice labels exceed the bounded metrics contract.",
                code="eval_metric_scope_too_wide",
            )
        try:
            numeric_score = Decimal(str(raw_score))
        except Exception as exc:
            raise EvalMetricScopeError(
                "Evaluation choice scores must be finite numbers.",
                code="eval_metric_output_unsupported",
            ) from exc
        if (
            not numeric_score.is_finite()
            or abs(numeric_score) > _EVAL_METRIC_ABS_SCORE_LIMIT_DECIMAL
        ):
            raise EvalMetricScopeError(
                "Evaluation choice scores must be finite numbers.",
                code="eval_metric_output_unsupported",
            )
        score_map[label_text] = float(numeric_score)
    return score_map


def _eval_metric_score_sql(eval_template) -> tuple[str, list[Any], str]:
    output_kind, public_output_type = _normalize_eval_metric_output_type(eval_template)
    if output_kind == "pass_fail":
        return (
            """
            CASE
                WHEN output_parent_type = 'object'
                THEN CASE WHEN output_text = 'Passed' THEN 1::numeric ELSE 0::numeric END
                ELSE NULL::numeric
            END
            """,
            [],
            public_output_type,
        )
    if output_kind == "score":
        return (
            """
            CASE
                WHEN output_parent_type = 'object'
                  AND output_json_type IN ('number', 'string')
                  AND length(output_text) <= %s
                  AND output_text ~ %s
                THEN CASE
                    WHEN abs(output_text::numeric) <= %s
                    THEN output_text::numeric
                    ELSE NULL::numeric
                END
                ELSE NULL::numeric
            END
            """,
            [
                EVAL_METRIC_NUMERIC_TEXT_MAX_CHARS,
                _EVAL_METRIC_NUMERIC_RE,
                EVAL_METRIC_ABS_SCORE_LIMIT,
            ],
            public_output_type,
        )

    score_map = _eval_metric_choice_score_map(eval_template)
    if not score_map:
        return (
            """
            CASE
                WHEN output_parent_type = 'object' THEN 1::numeric
                ELSE NULL::numeric
            END
            """,
            [],
            public_output_type,
        )
    return (
        """
        CASE
            WHEN output_parent_type <> 'object' THEN NULL::numeric
            WHEN output_json_type = 'object'
              AND length(object_score_text) <= %s
              AND object_score_text ~ %s
            THEN CASE
                WHEN abs(object_score_text::numeric) <= %s
                THEN object_score_text::numeric
                ELSE NULL::numeric
            END
            WHEN choice_label IS NOT NULL
            THEN COALESCE((%s::jsonb ->> choice_label)::numeric, 0::numeric)
            ELSE NULL::numeric
        END
        """,
        [
            EVAL_METRIC_NUMERIC_TEXT_MAX_CHARS,
            _EVAL_METRIC_NUMERIC_RE,
            EVAL_METRIC_ABS_SCORE_LIMIT,
            json.dumps(score_map, separators=(",", ":")),
        ],
        public_output_type,
    )


def _execute_eval_metric_query_with_deadline(
    deadline: ReadDeadline,
    execute,
    sql,
    params,
    many,
    context,
):
    """Shrink every PostgreSQL statement to the one request-owned wall."""

    remaining_ms = deadline.remaining_ms(floor_ms=1)
    context["cursor"].cursor.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (str(remaining_ms),),
    )
    result = execute(sql, params, many, context)
    deadline.remaining_ms(floor_ms=1)
    return result


@contextmanager
def _bounded_eval_metric_read(deadline: ReadDeadline):
    def execute_with_remaining_timeout(execute, sql, params, many, context):
        return _execute_eval_metric_query_with_deadline(
            deadline,
            execute,
            sql,
            params,
            many,
            context,
        )

    with transaction.atomic():
        if connection.vendor != "postgresql":
            yield
            deadline.remaining_ms(floor_ms=1)
            return
        with connection.execute_wrapper(execute_with_remaining_timeout):
            yield


def _eval_metric_workspace(request):
    return getattr(request, "workspace", None) or get_current_workspace()


def _get_eval_metric_template(request, eval_template_id):
    organization = _request_organization(request)
    if organization is None:
        return None
    return EvalTemplate.no_workspace_objects.filter(
        Q(owner=OwnerChoices.SYSTEM.value)
        | (
            Q(owner=OwnerChoices.USER.value, organization=organization)
            & _request_workspace_filter(request)
        ),
        id=eval_template_id,
        deleted=False,
    ).first()


def _fetch_eval_metric_buckets(
    *,
    eval_template,
    organization_id,
    workspace,
    window: BoundedDateTimeRange,
    deadline: ReadDeadline,
) -> tuple[list[tuple[Any, int, int, Decimal]], str]:
    """Return at most one database-native aggregate row per UTC day."""

    score_sql, score_params, output_type = _eval_metric_score_sql(eval_template)
    if window.empty:
        return [], output_type
    if connection.vendor != "postgresql":
        raise EvalMetricReadUnavailable("PostgreSQL is required for eval metrics")
    deadline.remaining_ms(floor_ms=1)

    table = connection.ops.quote_name(APICallLog._meta.db_table)
    where_sql = [
        "log.organization_id = %s",
        "log.source_id = %s",
        "log.status = %s",
        "log.deleted = FALSE",
        "log.created_at >= %s",
        "log.created_at < %s",
    ]
    params: list[Any] = [
        organization_id,
        str(eval_template.id),
        APICallStatusChoices.SUCCESS.value,
        window.start.replace(tzinfo=UTC),
        window.end.replace(tzinfo=UTC),
    ]

    if workspace is not None:
        if getattr(workspace, "is_default", False):
            where_sql.append("(log.workspace_id = %s OR log.workspace_id IS NULL)")
        else:
            where_sql.append("log.workspace_id = %s")
        params.append(workspace.id)

    for exclusion_start, exclusion_end in window.exclusions:
        where_sql.append("NOT (log.created_at >= %s AND log.created_at < %s)")
        params.extend(
            [
                exclusion_start.replace(tzinfo=UTC),
                exclusion_end.replace(tzinfo=UTC),
            ]
        )

    sql = f"""
        WITH scoped AS (
            SELECT
                log.created_at,
                CASE
                    WHEN jsonb_typeof(log.config) = 'object' THEN log.config
                    WHEN jsonb_typeof(log.config) = 'string'
                      AND left(ltrim(log.config #>> '{{}}'), 1) = '{{'
                    THEN (log.config #>> '{{}}')::jsonb
                    ELSE NULL::jsonb
                END AS payload
            FROM {table} AS log
            WHERE {" AND ".join(where_sql)}
        ),
        normalized AS (
            SELECT
                date_trunc('day', created_at AT TIME ZONE 'UTC') AS bucket,
                jsonb_typeof(payload -> 'output') AS output_parent_type,
                jsonb_typeof(payload #> '{{output,output}}') AS output_json_type,
                payload #> '{{output,output}}' AS output_json,
                payload #>> '{{output,output}}' AS output_text,
                payload #>> '{{output,output,score}}' AS object_score_text,
                CASE
                    WHEN jsonb_typeof(payload #> '{{output,output}}') = 'string'
                    THEN payload #>> '{{output,output}}'
                    WHEN jsonb_typeof(payload #> '{{output,output}}') = 'array'
                    THEN CASE
                        WHEN jsonb_array_length(payload #> '{{output,output}}') > 0
                        THEN payload #>> '{{output,output,0}}'
                        ELSE NULL
                    END
                    WHEN jsonb_typeof(payload #> '{{output,output}}') = 'object'
                    THEN COALESCE(
                        payload #>> '{{output,output,choice}}',
                        payload #>> '{{output,output,choices,0}}'
                    )
                    ELSE NULL
                END AS choice_label
            FROM scoped
        ),
        scored AS (
            SELECT bucket, {score_sql} AS score_value
            FROM normalized
        )
        SELECT
            bucket,
            COUNT(*)::bigint AS api_call_count,
            COUNT(score_value)::bigint AS valid_output_count,
            COALESCE(SUM(score_value), 0::numeric) AS score_sum
        FROM scored
        GROUP BY bucket
        ORDER BY bucket ASC
        LIMIT {EVAL_METRIC_MAX_BUCKETS + 1}
    """

    with connection.cursor() as cursor:
        cursor.execute(sql, [*params, *score_params])
        rows = list(cursor.fetchall())
    deadline.remaining_ms(floor_ms=1)
    if len(rows) > EVAL_METRIC_MAX_BUCKETS:
        raise EvalMetricReadUnavailable("eval metric bucket bound was exceeded")
    return rows, output_type


def _eval_metric_bucket_dates(window: BoundedDateTimeRange) -> list[datetime]:
    if window.empty or window.start >= window.end:
        return []
    first_day = window.start.date()
    last_day = (window.end - timedelta(microseconds=1)).date()
    bucket_count = (last_day - first_day).days + 1
    if bucket_count > EVAL_METRIC_MAX_BUCKETS:
        raise EvalMetricReadUnavailable("eval metric bucket bound was exceeded")
    return [
        datetime.combine(first_day + timedelta(days=index), datetime.min.time(), UTC)
        for index in range(bucket_count)
    ]


def get_eval_metric_data(
    eval_template,
    *,
    organization_id,
    workspace,
    window: BoundedDateTimeRange,
    deadline: ReadDeadline,
):
    """Build the complete bounded response without loading individual logs."""

    rows, output_type = _fetch_eval_metric_buckets(
        eval_template=eval_template,
        organization_id=organization_id,
        workspace=workspace,
        window=window,
        deadline=deadline,
    )
    by_day = {row[0].date(): row[1:] for row in rows}
    count_graph_data = []
    avg_graph_data = []
    total_calls = 0
    total_valid = 0
    total_score = Decimal(0)

    bucket_dates = _eval_metric_bucket_dates(window)
    for index, bucket in enumerate(bucket_dates):
        if index % EVAL_METRIC_BUCKET_DEADLINE_CHECK_INTERVAL == 0:
            deadline.remaining_ms(floor_ms=1)
        call_count, valid_count, score_sum = by_day.get(
            bucket.date(),
            (0, 0, Decimal(0)),
        )
        call_count = int(call_count)
        valid_count = int(valid_count)
        score_sum = Decimal(score_sum or 0)
        bucket_average = (
            round(float(score_sum / valid_count * 100), 2) if valid_count else 0
        )
        timestamp = bucket.isoformat().replace("+00:00", "Z")
        count_graph_data.append({"timestamp": timestamp, "value": call_count})
        avg_graph_data.append({"timestamp": timestamp, "value": bucket_average})
        total_calls += call_count
        total_valid += valid_count
        total_score += score_sum

    average = round(float(total_score / total_valid * 100), 2) if total_valid else 0
    deadline.remaining_ms(floor_ms=1)
    return {
        "base_eval_template_id": eval_template.id,
        "api_call_count": {
            "api_call_count": total_calls,
            "count_graph_data": count_graph_data,
        },
        "average": {
            "average": average,
            "avg_graph_data": avg_graph_data,
        },
        "metadata": {
            "window_start": window.start.replace(tzinfo=UTC).isoformat(),
            "window_end": window.end.replace(tzinfo=UTC).isoformat(),
            "interval": "day",
            "bucket_count": len(bucket_dates),
            "valid_output_count": total_valid,
            "invalid_output_count": total_calls - total_valid,
            "output_type": output_type,
            "query_complete": True,
            "query_sampled": False,
            "has_more": False,
            "max_window_days": EVAL_METRIC_MAX_WINDOW_DAYS,
        },
    }


def _execute_eval_log_query_with_deadline(
    deadline: ReadDeadline,
    execute,
    sql,
    params,
    many,
    context,
):
    """Give each PostgreSQL statement only the request wall that remains."""

    remaining_ms = deadline.remaining_ms(floor_ms=1)
    context["cursor"].cursor.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (str(remaining_ms),),
    )
    result = execute(sql, params, many, context)
    deadline.remaining_ms(floor_ms=1)
    return result


@contextmanager
def _bounded_eval_log_read(deadline: ReadDeadline):
    def execute_with_remaining_timeout(execute, sql, params, many, context):
        return _execute_eval_log_query_with_deadline(
            deadline,
            execute,
            sql,
            params,
            many,
            context,
        )

    if connection.vendor != "postgresql":
        with transaction.atomic():
            yield
            deadline.remaining_ms(floor_ms=1)
        return
    if connection.in_atomic_block:
        # Test harnesses and explicit callers can already own the transaction;
        # changing its isolation after prior fixture/application reads is illegal.
        # The shrinking statement wall still applies to every table statement.
        with connection.execute_wrapper(execute_with_remaining_timeout):
            yield
        deadline.remaining_ms(floor_ms=1)
        return

    with transaction.atomic():
        # Count, requested slice, settings, and feedback must describe one
        # snapshot. This is deliberately the transaction's first statement.
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        deadline.remaining_ms(floor_ms=1)
        with connection.execute_wrapper(execute_with_remaining_timeout):
            yield


def _validate_eval_log_page_scope(*, page_size: int, current_page: int) -> int:
    if page_size > EVAL_LOG_MAX_PAGE_SIZE:
        raise EvalLogScopeError(
            f"Evaluation logs support at most {EVAL_LOG_MAX_PAGE_SIZE} rows per page.",
            code="eval_log_page_too_large",
        )
    offset = current_page * page_size
    if offset > EVAL_LOG_MAX_OFFSET:
        raise EvalLogScopeError(
            "The requested evaluation log page is outside the bounded table range.",
            code="eval_log_page_out_of_range",
        )
    return offset


def _eval_log_column_names(column_data: list[dict[str, Any]]) -> dict[str, str]:
    return {
        str(column.get("id")): str(column.get("name"))
        for column in column_data
        if column.get("id") and column.get("name")
    }


def _validate_eval_log_column_data(column_data: Any) -> list[dict[str, Any]]:
    if not isinstance(column_data, list) or len(column_data) > EVAL_LOG_MAX_COLUMNS:
        raise EvalLogScopeError(
            "The evaluation log column configuration exceeds the bounded table scope.",
            code="eval_log_columns_too_wide",
        )
    seen_ids = set()
    for column in column_data:
        if not isinstance(column, dict):
            raise EvalLogScopeError(
                "The evaluation log column configuration is invalid.",
                code="eval_log_columns_invalid",
            )
        column_id = column.get("id")
        name = column.get("name")
        if (
            not isinstance(column_id, str)
            or not column_id
            or column_id in seen_ids
            or not isinstance(name, str)
            or not name
            or len(name) > EVAL_LOG_COLUMN_NAME_MAX_CHARS
        ):
            raise EvalLogScopeError(
                "The evaluation log column configuration is invalid.",
                code="eval_log_columns_invalid",
            )
        seen_ids.add(column_id)
    return column_data


def _eval_log_filter_datetime(value):
    parsed = value if isinstance(value, datetime) else parse_datetime(str(value))
    if parsed is None:
        raise EvalLogScopeError(
            "The evaluation log datetime filter is invalid.",
            code="eval_log_filter_invalid",
        )
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, UTC)
    return parsed


def _apply_eval_log_filters_to_queryset(
    logs: QuerySet,
    filters: list[dict[str, Any]],
    column_names: dict[str, str],
) -> QuerySet:
    """Push the finite created-at filter family into PostgreSQL."""

    supported_ops = {
        "equals",
        "not_equals",
        "greater_than",
        "greater_than_or_equal",
        "less_than",
        "less_than_or_equal",
        "between",
        "not_between",
    }
    for item in filters:
        column_id = str(item.get("column_id") or "")
        if column_id != "created_at" and column_names.get(column_id) != "Created At":
            raise EvalLogScopeError(
                "This evaluation log filter is not available for bounded paging.",
                code="eval_log_filter_unsupported",
            )
        config = item.get("filter_config") or {}
        operation = config.get("filter_op")
        if config.get("filter_type") != "datetime" or operation not in supported_ops:
            raise EvalLogScopeError(
                "This evaluation log filter is not available for bounded paging.",
                code="eval_log_filter_unsupported",
            )
        raw_value = config.get("filter_value")
        if operation in {"between", "not_between"}:
            if not isinstance(raw_value, list | tuple) or len(raw_value) != 2:
                raise EvalLogScopeError(
                    "The evaluation log datetime filter is invalid.",
                    code="eval_log_filter_invalid",
                )
            lower, upper = (_eval_log_filter_datetime(value) for value in raw_value)
            if lower > upper:
                raise EvalLogScopeError(
                    "The evaluation log datetime filter is invalid.",
                    code="eval_log_filter_invalid",
                )
            lookup = Q(created_at__gte=lower, created_at__lte=upper)
            logs = (
                logs.exclude(lookup)
                if operation == "not_between"
                else logs.filter(lookup)
            )
            continue

        parsed = _eval_log_filter_datetime(raw_value)
        if operation == "equals":
            logs = logs.filter(created_at__date=parsed.date())
        elif operation == "not_equals":
            logs = logs.exclude(created_at__date=parsed.date())
        else:
            lookup = {
                "greater_than": "created_at__gt",
                "greater_than_or_equal": "created_at__gte",
                "less_than": "created_at__lt",
                "less_than_or_equal": "created_at__lte",
            }[operation]
            logs = logs.filter(**{lookup: parsed})
    return logs


def _apply_eval_log_search_to_queryset(
    logs: QuerySet,
    search: dict[str, Any],
    *,
    request,
    organization,
    eval_template,
    column_data: list[dict[str, Any]],
) -> QuerySet:
    """Apply the current global text search without hydrating candidate rows."""

    if not search:
        return logs
    if set(search) - {"key", "type"}:
        raise EvalLogScopeError(
            "The evaluation log search shape is unsupported.",
            code="eval_log_search_unsupported",
        )
    key = search.get("key", "")
    search_types = search.get("type", ["text"])
    if not isinstance(key, str) or len(key) > EVAL_LOG_MAX_SEARCH_LENGTH:
        raise EvalLogScopeError(
            "The evaluation log search shape is unsupported.",
            code="eval_log_search_unsupported",
        )
    if not isinstance(search_types, list) or any(
        item not in {"text", "image", "audio"} for item in search_types
    ):
        raise EvalLogScopeError(
            "The evaluation log search shape is unsupported.",
            code="eval_log_search_unsupported",
        )
    key = key.strip()
    if not key:
        return logs
    if "text" not in search_types:
        return logs.none()

    annotations = {}
    predicate = Q()

    def add_text_expression(expression):
        nonlocal predicate
        alias = f"_eval_log_search_{len(annotations)}"
        annotations[alias] = Cast(expression, TextField())
        predicate |= Q(**{f"{alias}__icontains": key})

    visible_names = {
        str(column.get("name"))
        for column in column_data
        if column.get("is_visible", False) and column.get("name")
    }
    if len(visible_names) > EVAL_LOG_MAX_SEARCH_COLUMNS:
        raise EvalLogScopeError(
            "Evaluation log search supports at most 64 visible columns.",
            code="eval_log_search_unsupported",
        )
    for name in visible_names:
        if name == "Evaluation ID":
            add_text_expression(F("log_id"))
        elif name == "Created At":
            add_text_expression(F("created_at"))
        elif name == "Updated At":
            add_text_expression(F("updated_at"))
        elif name == "Source":
            add_text_expression(F("source"))
            add_text_expression(KeyTransform("source", "config"))
        elif name == "Criteria":
            if key.casefold() in str(eval_template.criteria or "").casefold():
                return logs
        elif name == "Tags":
            if key.casefold() in str(eval_template.eval_tags or "").casefold():
                return logs
        elif name == eval_template.name:
            add_text_expression(KeyTransform("output", "config"))
        elif name not in {"Evaluation Feedback", "Feedback Explanation"}:
            add_text_expression(KeyTransform(name, KeyTransform("mappings", "config")))
            add_text_expression(KeyTransform(name, "config"))

    if visible_names & {"Evaluation Feedback", "Feedback Explanation"}:
        feedback = Feedback.objects.filter(
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=Cast(OuterRef("log_id"), TextField()),
            organization_id=organization.id,
            deleted=False,
        ).filter(_request_workspace_filter(request))
        feedback_predicate = Q()
        if "Evaluation Feedback" in visible_names:
            feedback_predicate |= Q(value__icontains=key)
        if "Feedback Explanation" in visible_names:
            feedback_predicate |= Q(explanation__icontains=key)
        predicate |= Q(Exists(feedback.filter(feedback_predicate)))

    if not predicate.children:
        return logs.none()
    if annotations:
        logs = logs.annotate(**annotations)
    return logs.filter(predicate)


def _apply_eval_log_sort_to_queryset(
    logs: QuerySet,
    sort_config: list[dict[str, Any]],
    column_names: dict[str, str],
) -> QuerySet:
    if len(sort_config) > EVAL_LOG_MAX_SORT_COLUMNS:
        raise EvalLogScopeError(
            "Evaluation logs support at most three database sort columns.",
            code="eval_log_sort_unsupported",
        )
    field_by_name = {
        "Created At": "created_at",
        "Updated At": "updated_at",
        "Evaluation ID": "log_id",
        "Source": "source",
    }
    ordering = []
    ordered_fields = set()
    for item in sort_config:
        column_id = str(item.get("column_id") or "")
        column_name = column_names.get(column_id)
        if column_id in {"created_at", "updated_at", "log_id", "source"}:
            field_name = column_id
        else:
            field_name = field_by_name.get(column_name)
        if not field_name:
            raise EvalLogScopeError(
                "This evaluation log sort is not available for bounded paging.",
                code="eval_log_sort_unsupported",
            )
        descending = item.get("type") == "descending"
        expression = F(field_name)
        ordering.append(
            expression.desc(nulls_last=True)
            if descending
            else expression.asc(nulls_first=True)
        )
        ordered_fields.add(field_name)

    if "created_at" not in ordered_fields:
        ordering.append(F("created_at").desc(nulls_last=True))
    if "log_id" not in ordered_fields:
        ordering.append(F("log_id").desc(nulls_last=True))
    return logs.order_by(*ordering)


def _eval_log_required_keys_from_config(raw_config: Any) -> list[str]:
    try:
        config = json.loads(raw_config) if isinstance(raw_config, str) else raw_config
    except json.JSONDecodeError:
        config = {}
    if not isinstance(config, dict):
        return []
    required_keys = config.get("required_keys") or []
    if isinstance(required_keys, list) and required_keys:
        return [str(key) for key in required_keys[:EVAL_LOG_REQUIRED_KEYS_LIMIT]]
    mappings = config.get("mappings") or {}
    if not isinstance(mappings, dict):
        return []
    mapped_required_keys = mappings.get("required_keys")
    if isinstance(mapped_required_keys, list):
        return [str(key) for key in mapped_required_keys[:EVAL_LOG_REQUIRED_KEYS_LIMIT]]
    return [str(key) for key in list(mappings)[:EVAL_LOG_REQUIRED_KEYS_LIMIT]]


def _read_eval_log_column_data(
    *,
    eval_template,
    source: str,
    user,
    scoped_logs: QuerySet,
    deadline: ReadDeadline,
) -> list[dict[str, Any]]:
    setting = (
        EvalSettings.objects.filter(
            eval_id=eval_template.id,
            source=source,
            deleted=False,
            user=user,
        )
        .only("column_config")
        .first()
    )
    deadline.remaining_ms(floor_ms=1)
    if setting and isinstance(setting.column_config, list) and setting.column_config:
        return _validate_eval_log_column_data(setting.column_config)

    required_keys = []
    template_config = (
        eval_template.config if isinstance(eval_template.config, dict) else {}
    )
    configured_keys = template_config.get("required_keys") or []
    if isinstance(configured_keys, list):
        required_keys = [
            str(key) for key in configured_keys[:EVAL_LOG_REQUIRED_KEYS_LIMIT]
        ]
    if not required_keys:
        latest_log = (
            scoped_logs.only("config").order_by("-created_at", "-log_id").first()
        )
        deadline.remaining_ms(floor_ms=1)
        if latest_log is not None:
            required_keys = _eval_log_required_keys_from_config(latest_log.config)
    return _validate_eval_log_column_data(
        _build_eval_log_column_config(eval_template, source, required_keys)
    )


def _fetch_eval_log_page(
    logs: QuerySet,
    *,
    offset: int,
    page_size: int,
    deadline: ReadDeadline,
) -> tuple[list[Any], int]:
    """Count the filtered relation and hydrate only its requested finite slice."""

    deadline.remaining_ms(floor_ms=1)
    total_rows = logs.count()
    deadline.remaining_ms(floor_ms=1)
    page_logs = list(
        logs.only(
            "config",
            "log_id",
            "status",
            "created_at",
            "updated_at",
            "source",
            "organization_id",
        )[offset : offset + page_size]
    )
    deadline.remaining_ms(floor_ms=1)
    return page_logs, total_rows


def _read_eval_log_feedback(
    *,
    page_logs: list[Any],
    request,
    organization,
    column_data: list[dict[str, Any]],
    deadline: ReadDeadline,
) -> dict[str, tuple[Any, Any]]:
    needs_feedback = any(
        column.get("name") in {"Evaluation Feedback", "Feedback Explanation"}
        for column in column_data
    )
    if not page_logs or not needs_feedback:
        return {}
    if connection.vendor != "postgresql":
        raise EvalLogReadUnavailable(
            "PostgreSQL is required for bounded feedback reads"
        )

    source_ids = [str(log.log_id) for log in page_logs]
    rows = (
        Feedback.objects.filter(
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id__in=source_ids,
            organization_id=organization.id,
            deleted=False,
        )
        .filter(_request_workspace_filter(request))
        .order_by("source_id", "-created_at", "-id")
        .distinct("source_id")
        .values_list("source_id", "value", "explanation")
    )
    result = {
        str(source_id): (value, explanation) for source_id, value, explanation in rows
    }
    deadline.remaining_ms(floor_ms=1)
    return result


def _read_eval_log_table(request, query: dict[str, Any], deadline: ReadDeadline):
    if APICallLog is None:
        raise EvalLogReadUnavailable("APICallLog is unavailable")

    eval_template_id = str(query["eval_template_id"])
    page_size = query["page_size"]
    current_page = query["current_page_index"]
    source = query["source"]
    offset = _validate_eval_log_page_scope(
        page_size=page_size,
        current_page=current_page,
    )
    organization = _request_organization(request)

    with _bounded_eval_log_read(deadline):
        eval_template = _get_accessible_eval_template_for_request(
            eval_template_id,
            request,
        )
        base_logs = APICallLog.objects.filter(
            source_id=eval_template_id,
            organization=organization,
            status__in=[
                APICallStatusChoices.SUCCESS.value,
                APICallStatusChoices.ERROR.value,
            ],
            deleted=False,
        ).filter(_request_workspace_filter(request))
        if source in {"feedback", "eval_playground"}:
            base_logs = base_logs.filter(source=source)

        column_data = _read_eval_log_column_data(
            eval_template=eval_template,
            source=source,
            user=request.user,
            scoped_logs=base_logs,
            deadline=deadline,
        )
        column_names = _eval_log_column_names(column_data)
        logs = _apply_eval_log_filters_to_queryset(
            base_logs,
            query["filters"],
            column_names,
        )
        logs = _apply_eval_log_search_to_queryset(
            logs,
            query["search"],
            request=request,
            organization=organization,
            eval_template=eval_template,
            column_data=column_data,
        )
        logs = _apply_eval_log_sort_to_queryset(logs, query["sort"], column_names)
        page_logs, total_rows = _fetch_eval_log_page(
            logs,
            offset=offset,
            page_size=page_size,
            deadline=deadline,
        )
        feedback_by_log_id = _read_eval_log_feedback(
            page_logs=page_logs,
            request=request,
            organization=organization,
            column_data=column_data,
            deadline=deadline,
        )
        row_data = populate_log_row_data(
            eval_template,
            page_logs,
            column_names,
            feedback_by_log_id=feedback_by_log_id,
            deadline=deadline,
        )
        deadline.remaining_ms(floor_ms=1)

    return {
        "table": row_data,
        "column_config": column_data,
        "metadata": {
            "total_rows": total_rows,
            "total_pages": (total_rows + page_size - 1) // page_size,
            "current_page_index": current_page,
            "page_size": page_size,
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
    }


@workspace_read_only
class GetAPICallLogDetailsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=EvalApiLogTableQuerySerializer,
        responses={
            200: EvalApiLogTableResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            422: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        strict_response_validation=True,
    )
    def get(self, request, *args, **kwargs):
        deadline = ReadDeadline.start(EVAL_LOG_REQUEST_WALL_MS)
        try:
            result = _read_eval_log_table(
                request,
                request.validated_query_data,
                deadline,
            )
            return self._gm.success_response(result)
        except EvalTemplate.DoesNotExist:
            return self._gm.not_found(get_error_message("EVAL_TEMP_NOT_FOUND"))
        except EvalLogScopeError as exc:
            return self._gm.custom_error_response(
                drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                str(exc),
                code=exc.code,
            )
        except (ReadDeadlineExceeded, EvalLogReadUnavailable, DatabaseError):
            logger.warning(
                "eval_logs.bounded_read_unavailable",
                eval_template_id=str(
                    request.validated_query_data.get("eval_template_id", "")
                ),
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Evaluation logs are temporarily unavailable. Please retry.",
                code="eval_log_read_unavailable",
            )
        except Exception as exc:
            logger.exception(
                "eval_logs.details_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.internal_server_error_response(
                "Unable to load evaluation logs. Please try again later."
            )


class GetAPICallLogView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=EvalApiLogRowQuerySerializer,
        responses={200: EvalApiLogRowResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def get(self, request, *args, **kwargs):
        try:
            log_id = request.validated_query_data["log_id"]
            try:
                if APICallLog is None:
                    return self._gm.success_response([])
                log_row = APICallLog.objects.get(
                    log_id=log_id,
                    organization=_request_organization(request),
                )
            except APICallLog.DoesNotExist:
                return self._gm.bad_request(
                    get_error_message("LOG_ROW_FETCHING_FAILED")
                )
            row_data = {}

            config = parse_api_log_config(log_row.config)
            error_localizer = config.get("error_localizer", {})
            if not isinstance(error_localizer, dict):
                error_localizer = {}
            error_localizer_status = None
            error_localizer_message = None
            try:
                from model_hub.models.error_localizer_model import (
                    ErrorLocalizerTask,
                )

                task = ErrorLocalizerTask.objects.filter(
                    source_id=log_row.log_id
                ).first()
                if task:
                    error_localizer_status = task.status
                    error_localizer_message = task.error_message
                    # If the task finished but the APICallLog.config hasn't
                    # been patched yet (or the localizer failed), surface
                    # the structured result directly from the task row.
                    if (
                        not error_localizer
                        and task.status == "completed"
                        and task.error_analysis
                    ):
                        error_localizer = {
                            "error_analysis": task.error_analysis,
                            "selected_input_key": task.selected_input_key,
                            "input_types": task.input_types,
                            "input_data": task.input_data,
                        }
            except Exception:
                logger.exception("Failed to look up ErrorLocalizerTask")
            log_source = config.get("source", None) or log_row.source
            log_source = log_source.replace("_", " ").title() if log_source else None

            required_keys = config.get("required_keys", [])
            if not required_keys or len(required_keys) == 0:
                values = config.get("mappings", {})
                keys = list(values.keys()) if values else []

                if len(keys) > 0:
                    required_keys = keys

            values = config.get("mappings", {})
            if "required_keys" in values:
                required_keys = values.get("required_keys", [])

            row_data.update(
                {
                    "log_id": log_row.log_id,
                    "created_at": log_row.created_at,
                    "evaluation_id": log_row.log_id,
                    "source": log_source,
                    "required_keys": required_keys,
                    "values": config.get("mappings", {}),
                    "output": config.get("output", {}),
                    "input_data_types": config.get("input_data_types", {}),
                }
            )
            if error_localizer:
                row_data.update({"error_details": error_localizer})
            if error_localizer_status:
                row_data["error_localizer_status"] = error_localizer_status
            if error_localizer_message:
                row_data["error_localizer_message"] = error_localizer_message
            if log_source is not None:
                match log_source.lower():
                    case "dataset" | "dataset evaluation":
                        row_data.update({"dataset_id": config.get("dataset_id", None)})
                    case "tracer":
                        row_data.update(
                            {
                                "span_id": config.get("span_id", None),
                                "trace_id": config.get("trace_id", None),
                            }
                        )
                    case "prompt":
                        row_data.update(
                            {
                                "prompt_id": config.get("prompt_id", None),
                            }
                        )
                    case "optimization":
                        row_data.update(
                            {
                                "optimization_id": config.get("optimization_id", None),
                            }
                        )
                    case "experiment":
                        row_data.update(
                            {
                                "experiment_id": config.get("experiment_id", None),
                                "dataset_id": config.get("dataset_id", None),
                            }
                        )
            if request.validated_query_data.get("include_source_navigation", False):
                try:
                    nav = resolve_eval_log_source_navigation(
                        request=request, log_row=log_row, config=config
                    )
                except Exception:
                    logger.exception(
                        "eval_log_source_navigation.view_guard",
                        log_id=str(log_row.log_id),
                    )
                    nav = SourceNavigation("temporarily_unavailable")
                row_data["source_navigation"] = nav.as_dict()
            return self._gm.success_response(row_data)
        except Exception:
            logger.exception("Error fetching log row")
            return self._gm.bad_request(get_error_message("LOG_ROW_FETCHING_FAILED"))

    @validated_request(
        request_serializer=UpdateColumnConfigSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def patch(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            eval_id = validated_data.get("eval_id")
            if not eval_id:
                return self._gm.bad_request(get_error_message("EVAL_ID_REQUIRED."))
            column_config = validated_data.get("column_config")
            organization = _request_organization(request)
            try:
                _get_accessible_eval_template(eval_id, organization, request=request)
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found(get_error_message("EVAL_TEMP_NOT_FOUND"))

            try:
                setting = EvalSettings.objects.get(
                    eval_id=eval_id,
                    source=validated_data.get("source"),
                    user=request.user,
                )
                setting.column_config = column_config
                setting.save(update_fields=["column_config"])
            except EvalSettings.DoesNotExist:
                EvalSettings.objects.create(
                    eval_id=eval_id,
                    column_config=column_config,
                    source=validated_data.get("source"),
                    user=request.user,
                )
            return self._gm.success_response(
                "Successfully updated column configuration."
            )
        except Exception as e:
            logger.exception(f"Error updating column config: {str(e)}")
            return self._gm.bad_request(get_error_message("COLUMN_CONFIG_NOT_UPDATED"))

    def delete(self, request, *args, **kwargs):
        try:
            if APICallLog is None:
                return self._gm.success_response([])
            log_ids = request.data.get("log_ids", [])
            if not log_ids:
                return self._gm.bad_request(get_error_message("LOG_ID_REQUIRED"))

            logs = APICallLog.objects.filter(
                log_id__in=log_ids,
                organization=_request_organization(request),
                deleted=False,
            )
            if not logs.exists():
                return self._gm.bad_request(get_error_message("LOGS_NOT_FOUND"))

            now = timezone.now()
            logs.update(deleted=True, deleted_at=now)

            try:
                from model_hub.models.error_localizer_model import (
                    ErrorLocalizerSource,
                    ErrorLocalizerTask,
                )

                ErrorLocalizerTask.objects.filter(
                    source=ErrorLocalizerSource.PLAYGROUND,
                    source_id__in=log_ids,
                    deleted=False,
                ).update(deleted=True, deleted_at=now)
            except Exception:
                logger.exception("Failed to soft-delete playground localizer tasks")

            return self._gm.success_response(
                "Successfully deleted the selected log entries."
            )

        except Exception as e:
            logger.exception(f"Error in deleting logs: {str(e)}")
            return self._gm.bad_request(get_error_message("ERROR_DELETING_LOG"))


class CellErrorLocalizerView(APIView):
    """
    On-demand error localization for a single dataset cell.

    Use case: in the dataset detail drawer, the user opens an eval cell
    that doesn't have an `error_analysis` block (because the eval was
    run before error_localization was enabled, or the user wants a
    fresh run). They click "Run error localization" and we:

      1. Look up the cell + its UserEvalMetric (column.source_id) +
         the EvalTemplate.
      2. Resolve the metric's `mapping` (template_var → column UUID)
         against the row's other cells to build `input_data`.
      3. Pull the eval verdict + reason from `cell.value` /
         `cell.value_infos`.
      4. Upsert an `ErrorLocalizerTask(source=DATASET, source_id=cell.id,
         status=PENDING)` so the existing 30s Temporal schedule picks it
         up and processes it via `process_single_error_localization`.

    Returns the task id + status. The frontend then polls the cell
    detail / task status endpoint until `error_analysis` lands in
    `cell.value_infos`.

    POST /model-hub/cells/{cell_id}/run-error-localizer/
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ModelHubEmptyRequestSerializer,
        responses={
            200: CellErrorLocalizerResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, cell_id=None, *args, **kwargs):
        try:
            from model_hub.models.develop_dataset import Cell
            from model_hub.models.error_localizer_model import (
                ErrorLocalizerSource,
                ErrorLocalizerTask,
            )
            from model_hub.models.evals_metric import UserEvalMetric
            from model_hub.tasks.user_evaluation import (
                _get_input_type,
                _validate_error_localizer_fields,
            )

            org = _request_organization(request)

            from model_hub.utils.workspace_scope import request_workspace_filter

            try:
                cell = (
                    Cell.objects.select_related("column", "row", "dataset")
                    .filter(
                        request_workspace_filter(
                            request, field_name="column__dataset__workspace"
                        ),
                        id=cell_id,
                        deleted=False,
                        column__dataset__organization=org,
                    )
                    .get()
                )
            except Cell.DoesNotExist:
                return self._gm.not_found("Cell not found.")

            column = cell.column
            if column.source not in ("evaluation", "experiment_evaluation"):
                return self._gm.bad_request(
                    "Error localization is only available for evaluation cells."
                )

            try:
                uem = UserEvalMetric.objects.select_related("template").get(
                    id=column.source_id
                )
            except UserEvalMetric.DoesNotExist:
                return self._gm.bad_request(
                    "Could not find the evaluation metric for this cell."
                )

            template = uem.template
            if not template:
                return self._gm.bad_request(
                    "The underlying eval template no longer exists."
                )

            metric_config = uem.config or {}
            mapping = metric_config.get("mapping") or {}

            # Build input_data: resolve each template variable to its column
            # value on the same row.
            input_data = {}
            row_id = cell.row_id
            if mapping:
                col_ids = [
                    str(v)
                    for v in mapping.values()
                    if isinstance(v, str) and len(v) == 36
                ]
                # Bulk fetch the source cells in one query
                source_cells = {
                    str(c.column_id): c
                    for c in Cell.objects.filter(
                        row_id=row_id, column_id__in=col_ids, deleted=False
                    )
                }
                for var_name, col_uuid in mapping.items():
                    if not isinstance(col_uuid, str):
                        continue
                    src = source_cells.get(str(col_uuid))
                    if src is not None:
                        input_data[var_name] = src.value or ""

            # If the mapping was empty (no template vars), there's nothing
            # for the localizer to chew on.
            if not input_data:
                return self._gm.bad_request(
                    "Cannot run error localization — this eval has no input "
                    "variable mapping. Add at least one mapping in the eval "
                    "config and re-run the eval first."
                )

            # Pull the eval verdict + explanation from the cell.
            value_infos = cell.value_infos
            if isinstance(value_infos, str):
                try:
                    value_infos = json.loads(value_infos)
                except Exception:
                    value_infos = {}
            if not isinstance(value_infos, dict):
                value_infos = {}

            eval_result = cell.value or ""
            eval_explanation = value_infos.get("reason") or ""

            input_keys = list(input_data.keys())
            input_types = _get_input_type(input_data)
            rule_prompt = (
                (template.config or {}).get("rule_prompt")
                or template.criteria
                or template.description
            )

            initial_status, error_message = _validate_error_localizer_fields(
                rule_prompt, input_data, eval_result
            )

            workspace = cell.dataset.workspace if cell.dataset else None
            if not workspace:
                from accounts.models.workspace import Workspace

                workspace = Workspace.objects.filter(
                    organization=org, is_default=True, is_active=True
                ).first()

            # Upsert the task. If a previous task already exists for this
            # cell (e.g. failed run), reset it to PENDING and let the
            # schedule pick it up again.
            task = ErrorLocalizerTask.objects.filter(source_id=cell.id).first()
            if task:
                task.eval_template = template
                task.eval_result = eval_result
                task.eval_explanation = eval_explanation
                task.input_data = input_data
                task.input_keys = input_keys
                task.input_types = input_types
                task.rule_prompt = rule_prompt
                task.status = initial_status
                task.error_message = error_message
                task.error_analysis = {}
                task.selected_input_key = None
                task.save()
            else:
                task = ErrorLocalizerTask.objects.create(
                    eval_template=template,
                    source=ErrorLocalizerSource.DATASET,
                    source_id=cell.id,
                    input_data=input_data,
                    input_keys=input_keys,
                    input_types=input_types,
                    eval_result=eval_result,
                    eval_explanation=eval_explanation,
                    rule_prompt=rule_prompt,
                    organization=org,
                    workspace=workspace,
                    status=initial_status,
                    error_message=error_message,
                )

            return self._gm.success_response(
                {
                    "task_id": str(task.id),
                    "cell_id": str(cell.id),
                    "status": task.status,
                    "error_message": task.error_message,
                }
            )
        except Exception as exc:
            logger.exception(
                "cell_error_localizer_start_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Error localization could not be started")

    @swagger_auto_schema(
        responses={
            200: CellErrorLocalizerResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, cell_id=None, *args, **kwargs):
        """
        Poll endpoint — returns the current state of the localizer task
        for a given cell, including the analysis once completed.
        """
        try:
            from model_hub.models.develop_dataset import Cell
            from model_hub.models.error_localizer_model import ErrorLocalizerTask

            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            try:
                cell = Cell.objects.filter(
                    request_workspace_filter(
                        request, field_name="column__dataset__workspace"
                    ),
                    id=cell_id,
                    deleted=False,
                    column__dataset__organization=org,
                ).get()
            except Cell.DoesNotExist:
                return self._gm.not_found("Cell not found.")

            # Prefer task row when present, but fall back to stored cell metadata
            # so callers can still retrieve results after task lifecycle changes.
            stored_error_analysis = None
            stored_selected_input_key = None
            stored_input_data = None
            stored_input_types = None
            value_infos = cell.value_infos
            if isinstance(value_infos, str):
                try:
                    value_infos = json.loads(value_infos)
                except Exception:
                    value_infos = {}
            if isinstance(value_infos, dict):
                stored_error_analysis = value_infos.get("error_analysis")
                stored_selected_input_key = value_infos.get("selected_input_key")
                stored_input_data = value_infos.get("input_data")
                stored_input_types = value_infos.get("input_types")

            task = ErrorLocalizerTask.objects.filter(source_id=cell.id).first()
            if not task:
                # If analysis already landed on the cell, surface it as a completed state.
                if stored_error_analysis is not None:
                    return self._gm.success_response(
                        {
                            "cell_id": str(cell.id),
                            "status": "completed",
                            "error_analysis": stored_error_analysis,
                            "selected_input_key": stored_selected_input_key,
                            "input_data": stored_input_data,
                            "input_types": stored_input_types,
                            "error_message": None,
                        }
                    )
                return self._gm.success_response(
                    {
                        "cell_id": str(cell.id),
                        "status": None,
                        "error_analysis": None,
                        "selected_input_key": None,
                        "input_data": None,
                        "input_types": None,
                        "error_message": None,
                    }
                )
            return self._gm.success_response(
                {
                    "task_id": str(task.id),
                    "cell_id": str(cell.id),
                    "status": task.status,
                    "error_analysis": (
                        task.error_analysis
                        if task.error_analysis is not None
                        else stored_error_analysis
                    ),
                    "selected_input_key": (
                        task.selected_input_key
                        if task.selected_input_key is not None
                        else stored_selected_input_key
                    ),
                    "input_data": (
                        task.input_data
                        if task.input_data is not None
                        else stored_input_data
                    ),
                    "input_types": (
                        task.input_types
                        if task.input_types is not None
                        else stored_input_types
                    ),
                    "error_message": task.error_message,
                }
            )
        except Exception as exc:
            logger.exception(
                "cell_error_localizer_status_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Error localization status could not be loaded")


@workspace_read_only
class EvalMetricView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _read(self, request, payload):
        deadline = ReadDeadline.start(EVAL_METRIC_REQUEST_WALL_MS)
        try:
            if APICallLog is None:
                return self._gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Evaluation metrics are temporarily unavailable. Please retry.",
                    code="eval_metric_read_unavailable",
                )

            eval_template_id = str(payload["eval_template_id"])
            window = _resolve_eval_metric_window(payload["filters"])
            organization = _request_organization(request)
            workspace = _eval_metric_workspace(request)

            with _bounded_eval_metric_read(deadline):
                eval_template = _get_eval_metric_template(request, eval_template_id)
                if eval_template is None:
                    return self._gm.bad_request("EvalTemplate not found")
                response_data = get_eval_metric_data(
                    eval_template,
                    organization_id=organization.id,
                    workspace=workspace,
                    window=window,
                    deadline=deadline,
                )
            return self._gm.success_response(response_data)
        except EvalMetricScopeError as exc:
            return self._gm.custom_error_response(
                drf_status.HTTP_422_UNPROCESSABLE_ENTITY,
                str(exc),
                code=exc.code,
            )
        except (ReadDeadlineExceeded, EvalMetricReadUnavailable, DatabaseError):
            logger.warning(
                "eval_metric_bounded_read_unavailable",
                eval_template_id=str(payload.get("eval_template_id", "")),
            )
            return self._gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                "Evaluation metrics are temporarily unavailable. Please retry.",
                code="eval_metric_read_unavailable",
            )
        except Exception as exc:
            logger.exception(
                "eval_metric_read_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation metrics could not be loaded")

    @validated_request(
        query_serializer=EvalMetricQuerySerializer,
        responses={
            200: EvalMetricResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            422: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        strict_response_validation=True,
    )
    def get(self, request, *args, **kwargs):
        return self._read(request, request.validated_query_data)

    @validated_request(
        request_serializer=EvalMetricRequestSerializer,
        responses={
            200: EvalMetricResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            422: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        strict_response_validation=True,
    )
    def post(self, request, *args, **kwargs):
        return self._read(request, request.validated_data)


@workspace_read_only
class GetEvalTemplateNameView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateNamesRequestSerializer,
        responses={
            200: EvalTemplateNamesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request):
        try:
            from model_hub.utils.eval_list import build_eval_list_queryset

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None)
            search_text = request.validated_data.get("search_text", "")
            eval_templates = (
                build_eval_list_queryset(
                    organization=organization,
                    workspace=workspace,
                    owner_filter="all",
                    search=search_text,
                )
                .only("id", "name", "description")
                .order_by("name", "id")
            )
            eval_template_names = [
                {
                    "id": str(eval_template.id),
                    "name": eval_template.name,
                    "description": eval_template.description or "",
                }
                for eval_template in eval_templates
            ]
            return self._gm.success_response(eval_template_names)
        except Exception as exc:
            logger.exception(
                "eval_template_names_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template names could not be loaded")


@workspace_read_only
class GetEvalTemplates(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def process_graph_data_and_send_ws(
        self, dates, template_logs_map, data, template_map, start_date
    ):
        eval_template_id = data.get("id")
        try:
            # Use pre-fetched logs instead of querying database again
            eval_template = template_map.get(str(eval_template_id), None)

            template_logs = template_logs_map.get(str(eval_template_id), [])

            daily_averages = []
            error_rates = []

            for day in dates:
                # Filter logs for this day in memory
                day_logs = [
                    log for log in template_logs if log["created_at"].date() == day
                ]

                average = calculate_eval_average(eval_template, day_logs)
                daily_averages.append({"date": day, "value": average})

                # Count error logs in memory
                error_rate = len(
                    [
                        log
                        for log in day_logs
                        if log["status"] == APICallStatusChoices.ERROR.value
                    ]
                )
                error_rates.append({"date": day, "value": error_rate})

            avg_graph_data = self.generate_date_range_data(start_date, daily_averages)
            error_rate_data = self.generate_date_range_data(start_date, error_rates)

            if daily_averages:
                max_avg = max(daily_averages, key=lambda x: x["value"])
            else:
                max_avg = None

            if error_rates:
                max_error_rate = max(error_rates, key=lambda x: x["value"])
            else:
                max_error_rate = None

            max_avg_value = max_avg["value"] if max_avg else 0
            max_error_rate_value = max_error_rate["value"] if max_error_rate else 0
            max_axis = math.ceil(max(max_avg_value, max_error_rate_value))

            new_average = {
                "avg_graph_data": avg_graph_data,
            }

            data.update(
                {
                    "average": new_average,
                    "error_rate": error_rate_data,
                    "max_axis": max_axis,
                }
            )
            return data

        except Exception as exc:
            logger.exception(
                "legacy_eval_template_graph_data_failed",
                eval_template_id=str(eval_template_id),
                error_type=type(exc).__name__,
            )
            raise

    def generate_date_range_data(self, start_date, template_data):
        """Generate time series data for the last 30 days"""
        date_range = []
        current_date = start_date

        # Create a lookup dict for existing data
        data_lookup = (
            {item["date"]: item["value"] for item in template_data}
            if template_data
            else {}
        )

        for _ in range(31):
            date_str = current_date.strftime("%Y-%m-%dT00:00:00")
            date_range.append(
                {
                    "timestamp": date_str,
                    "value": data_lookup.get(current_date.date(), 0),
                }
            )
            current_date += timedelta(days=1)

        return date_range

    def prepare_template_data(self, template, template_logs_map):
        template_id = str(template.id)
        call_logs = template_logs_map.get(template_id, [])

        # Calculate metrics efficiently
        last30_run = len(call_logs)

        # Get updated_at efficiently
        if call_logs and len(call_logs) > 0:
            # Sort in memory instead of database query
            latest_log = max(call_logs, key=lambda x: x["updated_at"])
            updated_at = latest_log["updated_at"].isoformat()
        else:
            updated_at = template.updated_at.isoformat()

        # Calculate average efficiently
        average = (
            calculate_eval_average(template, call_logs)
            if call_logs and len(call_logs) > 0
            else 0
        )

        template_data = {
            "id": template_id,
            "max_axis": None,
            "eval_template_name": template.name,
            "average": {
                "average": average,
                "avg_graph_data": [],
            },
            "error_rate": [],
            "last30_run": last30_run,
            "updated_at": updated_at,
        }

        return template_data

    @validated_request(
        request_serializer=LegacyEvalTemplatesRequestSerializer,
        responses={
            200: LegacyEvalTemplatesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            if APICallLog is None:
                return self._gm.success_response([])
            request_data = request.validated_data
            page_size = request_data.get("page_size", 10)
            current_page = request_data.get("current_page_index", 0)
            search_text = request_data.get("search_text", "")
            sort_config_list = request_data.get("sort", [])
            sort_config = sort_config_list[0] if len(sort_config_list) > 0 else {}
            # Calculate date range
            end_date = timezone.now()
            start_date = end_date - timedelta(days=30)

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            used_template_ids = list(
                APICallLog.objects.filter(organization=organization)
                .filter(deleted=False)
                .exclude(source_id__isnull=True)
                .exclude(source_id__exact="")
                .values_list("source_id", flat=True)
                .distinct()
            )

            if not used_template_ids:
                return self._gm.success_response(
                    {
                        "row_data": [],
                        "total_rows": 0,
                        "data_available": False,
                    }
                )

            sort_by = sort_config.get("column_id", "updated_at")
            sort_order = sort_config.get("type", "descending")

            if sort_order == "descending":
                sort_order = "DESC"
            else:
                sort_order = "ASC"

            # Paginate FIRST to get only the template IDs we need
            rows = get_all_usage_templates(
                used_template_ids,
                search_text,
                organization.id,
                sort_order,
                sort_by,
                page_size,
                current_page * page_size,
                (
                    getattr(request, "workspace", None).id
                    if getattr(request, "workspace", None)
                    else None
                ),
            )
            paginated_data = []
            paginated_template_ids = []
            total_rows = 0
            for row in rows:
                result = {
                    "id": row[0],
                    "max_axis": None,
                    "eval_template_name": row[1],
                    "average": {"avg_graph_data": [], "average": 0},
                    "error_rate": [],
                    "last30_run": row[2],
                    "updated_at": row[3],
                }

                paginated_data.append(result)
                paginated_template_ids.append(row[0])
                total_rows = row[4]

            # Fetch logs ONLY for paginated templates (not all templates)
            if APICallLog is None:
                logs = []
            else:
                logs = APICallLog.objects.filter(
                    organization=organization,
                    deleted=False,
                    created_at__gte=start_date,
                    source_id__in=paginated_template_ids,
                ).values("source_id", "created_at", "status", "config", "updated_at")

            template_logs_map = defaultdict(list)
            for log in logs:
                if log["source_id"] is not None:
                    template_logs_map[str(log["source_id"])].append(log)

            templates = list(
                EvalTemplate.no_workspace_objects.filter(id__in=paginated_template_ids)
            )
            template_map = {str(template.id): template for template in templates}
            # Get dates efficiently for paginated templates
            dates = set()
            for template_id in paginated_template_ids:
                template_logs = template_logs_map.get(str(template_id), [])
                for log in template_logs:
                    dates.add(log["created_at"].date())
            dates = sorted(dates)

            final_data = []

            # Helper function to bind context for thread pool execution
            def process_graph_data(data):
                return self.process_graph_data_and_send_ws(
                    dates, template_logs_map, data, template_map, start_date
                )

            # Wrap function with OTel context propagation for thread safety
            wrapped_process_graph_data = wrap_for_thread(process_graph_data)

            with ThreadPoolExecutor(max_workers=20) as executor:
                results = list(
                    executor.map(
                        wrapped_process_graph_data,
                        paginated_data,
                    )
                )
                final_data.extend(results)

            return self._gm.success_response(
                {
                    "row_data": final_data,
                    "total_rows": total_rows,
                    "data_available": len(paginated_template_ids) != 0,
                }
            )

        except Exception as exc:
            logger.exception(
                "legacy_eval_template_list_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation templates could not be loaded")


@workspace_read_only
class EvalTemplateListView(APIView):
    """
    POST /model-hub/eval-templates/list/

    Returns paginated eval template list with filtering, search, and 30-day metrics.
    All inputs and outputs are validated with Pydantic schemas.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalListRequestSerializer,
        responses={
            200: EvalTemplateListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        from model_hub.types import EvalListItem, EvalListResponse
        from model_hub.utils.eval_list import (
            build_eval_list_queryset,
            count_eval_categories,
            derive_eval_type,
            derive_output_type,
            fetch_version_metadata,
            get_organization_display_name,
            normalize_search_for_name,
        )

        try:
            req = request.validated_data

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None)

            # 2. Build queryset with prefetch to avoid N+1
            search = (req.get("search") or "").strip()
            for_agent = getattr(request, "mcp_response", False)
            sent_filters = request.data.get("filters")
            if for_agent and isinstance(sent_filters, dict):
                # An unknown key is dropped by the serializer, so the answer would
                # be the unfiltered list under a filter that was never applied.
                known = EvalListRequestSerializer().fields["filters"].fields  # type: ignore[attr-defined]
                unknown = sorted(set(sent_filters) - set(known))
                if unknown:
                    return self._gm.bad_request(
                        f"Unknown filters: {', '.join(unknown)}. "
                        f"Use one of: {', '.join(known)}."
                    )
            qs = build_eval_list_queryset(
                organization=organization,
                workspace=workspace,
                owner_filter=req.get("owner_filter", "all"),
                search=None if for_agent else req.get("search"),
                filters=req.get("filters"),
                filter_combinator=req.get("filter_combinator", "and"),
            )
            if for_agent and search:
                # An agent searches for what it wants to check, which the name
                # of an evaluation often does not say.
                qs = qs.filter(
                    normalize_search_for_name(search) | Q(description__icontains=search)
                )

            # Prefetch evaluators + user and versions + user to avoid N+1 in get_created_by_name
            from django.db.models import Prefetch

            from model_hub.models.evals_metric import EvalTemplateVersion, Evaluator

            qs = qs.prefetch_related(
                Prefetch(
                    "evaluators",
                    queryset=Evaluator.objects.select_related("user").filter(
                        user__isnull=False
                    )[:1],
                    to_attr="_prefetched_evaluators",
                ),
            ).select_related("organization")

            # 3. Sort
            order_field = req.get("sort_by", "updated_at")
            if req.get("sort_order", "desc") == "desc":
                order_field = f"-{order_field}"
            qs = qs.order_by(order_field)

            total = qs.count()
            page = req.get("page", 0)
            page_size = req.get("page_size", 25)
            offset = page * page_size
            templates = list(qs[offset : offset + page_size])

            # Every other filter applies, so a count is what picking that
            # category would list; the picked ones must not empty the rest.
            untagged_filters = {
                key: value
                for key, value in (req.get("filters") or {}).items()
                if key != "tags"
            }
            category_counts = count_eval_categories(
                build_eval_list_queryset(
                    organization=organization,
                    workspace=workspace,
                    owner_filter=req.get("owner_filter", "all"),
                    search=req.get("search"),
                    filters=untagged_filters,
                    filter_combinator=req.get("filter_combinator", "and"),
                ).values_list("eval_tags", flat=True)
            )

            # 6. Bulk-fetch version creator names for user-owned templates
            user_template_ids = [
                str(t.id) for t in templates if t.owner != OwnerChoices.SYSTEM.value
            ]
            version_creators = {}
            if user_template_ids:
                versions = (
                    EvalTemplateVersion.objects.filter(
                        eval_template_id__in=user_template_ids, created_by__isnull=False
                    )
                    .select_related("created_by")
                    .order_by("eval_template_id", "version_number")
                    .distinct("eval_template_id")
                )
                for v in versions:
                    name = getattr(v.created_by, "name", "") or ""
                    version_creators[str(v.eval_template_id)] = (
                        name.strip() if name.strip() else v.created_by.email
                    )

            version_counts, default_version_numbers = fetch_version_metadata(
                str(t.id) for t in templates
            )

            # 8. Build response items
            items = []
            for template in templates:
                tid = str(template.id)

                eval_type = derive_eval_type(template)

                # Fast created_by resolution
                if template.owner == OwnerChoices.SYSTEM.value:
                    created_by = "System"
                else:
                    # Try prefetched evaluators first
                    prefetched = getattr(template, "_prefetched_evaluators", [])
                    if prefetched and prefetched[0].user:
                        u = prefetched[0].user
                        created_by = (getattr(u, "name", "") or "").strip() or u.email
                    else:
                        created_by = version_creators.get(tid) or (
                            get_organization_display_name(template)
                        )

                vcount = version_counts.get(tid, 0)
                default_vnum = default_version_numbers.get(tid)
                items.append(
                    EvalListItem(
                        id=tid,
                        name=template.name,
                        display_name=(template.config or {}).get("display_name"),
                        model=template.model,
                        jev_mapping=(template.config or {}).get("jev_mapping"),
                        template_type=template.template_type or "single",
                        eval_type=eval_type,
                        output_type=derive_output_type(template),
                        owner=(
                            "system"
                            if template.owner == OwnerChoices.SYSTEM.value
                            else "user"
                        ),
                        created_by_name=created_by,
                        version_count=max(vcount, 1),
                        current_version=(f"V{default_vnum}" if default_vnum else "V1"),
                        last_updated=template.updated_at.isoformat(),
                        thirty_day_chart=[],
                        thirty_day_error_rate=[],
                        thirty_day_run_count=0,
                        tags=template.eval_tags or [],
                    )
                )

            # 8. Return validated response
            response = EvalListResponse(
                items=[item.model_dump() for item in items],
                total=total,
                page=page,
                page_size=page_size,
                category_counts=category_counts,
            )
            result = response.model_dump()
            if for_agent:
                # They count the matches by name only; an agent also searches texts.
                result.pop("category_counts", None)
                # What it checks and what it reads: without these an agent has
                # to open every evaluation to choose one.
                from model_hub.utils.eval_validators import (
                    get_required_mapping_keys_for_template,
                )

                for row, template in zip(result["items"], templates, strict=True):
                    row["description"] = template.description or ""
                    row["required_keys"] = get_required_mapping_keys_for_template(
                        template
                    )
            return self._gm.success_response(result)

        except Exception as exc:
            logger.exception(
                "eval_template_list_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluations could not be loaded")


@workspace_read_only
class EvalTemplateListChartsView(APIView):
    """
    POST /model-hub/eval-templates/list-charts/

    Returns 30-day chart data (run counts + error rates) for a list of template IDs.
    Uses ClickHouse for fast analytics. Called separately from the list API so the
    table renders instantly while charts load async.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateListChartsRequestSerializer,
        responses={
            200: EvalTemplateListChartsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            template_ids = request.validated_data.get("template_ids", [])
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None) or get_current_workspace()
            result = read_eval_list_charts(
                organization,
                workspace,
                template_ids,
            )
            return self._gm.success_response(result)
        except Exception as exc:
            logger.exception(
                "eval_list_charts_request_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation charts could not be loaded")


class EvalTemplateBulkDeleteView(APIView):
    """
    POST /model-hub/eval-templates/bulk-delete/

    Soft-delete multiple eval templates. Only user-owned templates can be deleted.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateBulkDeleteRequestSerializer,
        responses={
            200: EvalTemplateBulkDeleteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from model_hub.types import BulkDeleteRequest, BulkDeleteResponse

        try:
            try:
                req = BulkDeleteRequest(
                    template_ids=[
                        str(template_id)
                        for template_id in request.validated_data["template_ids"]
                    ]
                )
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            from model_hub.models.develop_dataset import Cell, Column, Dataset

            deletable_qs = EvalTemplate.no_workspace_objects.filter(
                id__in=req.template_ids,
                organization=organization,
                owner=OwnerChoices.USER.value,
                deleted=False,
            ).filter(_request_workspace_filter(request))

            if deletable_qs.filter(workspace__isnull=True).exists() and not (
                _caller_may_delete_org_level_eval_template(request, organization)
            ):
                return self._gm.forbidden_response(
                    "Only organization Admins and Owners may delete organization-level evaluation templates"
                )

            with transaction.atomic():
                delete_ts = timezone.now()
                deleted_template_ids = list(deletable_qs.values_list("id", flat=True))
                deleted_count = (
                    EvalTemplate.no_workspace_objects.filter(
                        id__in=deleted_template_ids,
                        deleted=False,
                    ).update(deleted=True, deleted_at=delete_ts)
                    if deleted_template_ids
                    else 0
                )

                # One audit row per template this request actually deleted.
                if deleted_count:
                    for deleted_template in EvalTemplate.all_objects.filter(
                        id__in=deleted_template_ids,
                        organization=organization,
                        deleted_at=delete_ts,
                    ):
                        audit_eval_template_change(
                            request,
                            deleted_template,
                            eval_template_audit.DELETED,
                            organization=organization,
                            route="bulk-delete",
                        )

                # Fetch all UserEvalMetrics bound to the templates actually deleted
                # Scoped to the requesting org to prevent cross-tenant cascade
                metrics = (
                    list(
                        UserEvalMetric.objects.filter(
                            template_id__in=deleted_template_ids,
                            organization=organization,
                            deleted=False,
                        ).values_list("id", "dataset_id")
                    )
                    if deleted_template_ids
                    else []
                )

                if metrics:
                    metric_ids = {str(m[0]) for m in metrics}
                    dataset_ids = {m[1] for m in metrics}

                    # Find eval result columns scoped by dataset (indexed)
                    eval_cols = list(
                        Column.objects.filter(
                            dataset_id__in=dataset_ids,
                            source=SourceChoices.EVALUATION.value,
                            source_id__in=metric_ids,
                            deleted=False,
                        ).values_list("id", "dataset_id", flat=False)
                    )

                    # Build set of eval column IDs for dependent column lookup
                    eval_col_ids = {row[0] for row in eval_cols}
                    all_col_ids = set(eval_col_ids)

                    # Find dependent columns (reason, tags) scoped by dataset
                    if eval_col_ids:
                        eval_col_suffixes = {
                            f"{ecid}-sourceid-"
                            for ecid in (str(eid) for eid in eval_col_ids)
                        }
                        dep_cols = list(
                            Column.objects.filter(
                                dataset_id__in=dataset_ids,
                                source__in=[
                                    SourceChoices.EVALUATION_REASON.value,
                                    SourceChoices.EVALUATION_TAGS.value,
                                ],
                                deleted=False,
                            ).values_list("id", "source_id")
                        )
                        for col_id, source_id in dep_cols:
                            if source_id and any(
                                sfx in source_id for sfx in eval_col_suffixes
                            ):
                                all_col_ids.add(col_id)

                    if all_col_ids:
                        # Bulk soft-delete cells
                        Cell.objects.filter(
                            column_id__in=all_col_ids, deleted=False
                        ).update(deleted=True, deleted_at=timezone.now())

                        # Bulk soft-delete columns
                        Column.objects.filter(id__in=all_col_ids).update(
                            deleted=True, deleted_at=timezone.now()
                        )

                        # Fix column_order per affected dataset
                        col_id_strs = {str(c) for c in all_col_ids}
                        affected_datasets = list(
                            Dataset.objects.filter(id__in=dataset_ids)
                        )
                        datasets_to_update = []
                        for ds in affected_datasets:
                            if ds.column_order:
                                new_order = [
                                    c for c in ds.column_order if c not in col_id_strs
                                ]
                                if len(new_order) != len(ds.column_order):
                                    ds.column_order = new_order
                                    datasets_to_update.append(ds)
                        if datasets_to_update:
                            Dataset.objects.bulk_update(
                                datasets_to_update, ["column_order"]
                            )

                    # Soft-delete the metrics themselves
                    UserEvalMetric.objects.filter(
                        id__in=[m[0] for m in metrics]
                    ).update(deleted=True, deleted_at=timezone.now())

                # EvalSettings has no org field; gate through the exact templates deleted above.
                EvalSettings.objects.filter(
                    eval_id__in=EvalTemplate.all_objects.filter(
                        id__in=req.template_ids,
                        organization=organization,
                        owner=OwnerChoices.USER.value,
                        deleted_at=delete_ts,
                    ).values_list("id", flat=True),
                    deleted=False,
                ).update(deleted=True, deleted_at=delete_ts)

            response = BulkDeleteResponse(deleted_count=deleted_count)
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "eval_template_bulk_delete_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation templates could not be deleted")


_EVAL_NAME_EXISTS_MESSAGE = "An evaluation with this name already exists."


@dataclass(frozen=True)
class _UserEvalNameError:
    message: str
    code: ApiErrorCode | None = None
    existing_template_id: str | None = None


def _visible_existing_eval_template_id(
    cleaned_name: str,
    organization: Any,
    *,
    request: Any = None,
    exclude_id: Any = None,
) -> str | None:
    user = getattr(request, "user", None)
    if request is None or getattr(user, "is_authenticated", False) is not True:
        return None

    if (
        organization is not None
        and request_organization(request) == organization
        and not withholds_workspace_rows(request)
    ):
        user_matches = EvalTemplate.no_workspace_objects.filter(
            name=cleaned_name,
            owner=OwnerChoices.USER.value,
            organization=organization,
            deleted=False,
            visible_ui=True,
        ).filter(request_workspace_filter(request))
        if exclude_id is not None:
            user_matches = user_matches.exclude(id=exclude_id)
        visible_user_id = user_matches.values_list("id", flat=True).first()
        if visible_user_id is not None:
            return str(visible_user_id)

    system_matches = EvalTemplate.no_workspace_objects.filter(
        name=cleaned_name,
        owner=OwnerChoices.SYSTEM.value,
        deleted=False,
        visible_ui=True,
    )
    if exclude_id is not None:
        system_matches = system_matches.exclude(id=exclude_id)
    visible_system_id = system_matches.values_list("id", flat=True).first()
    return str(visible_system_id) if visible_system_id is not None else None


def _user_eval_name_error_response(name_error: _UserEvalNameError) -> Response:
    extra = (
        {"existing_template_id": name_error.existing_template_id}
        if name_error.existing_template_id is not None
        else None
    )
    return Response(
        build_error_envelope(
            name_error.message,
            status_code=drf_status.HTTP_400_BAD_REQUEST,
            code=name_error.code.value if name_error.code is not None else None,
            extra=extra,
        ),
        status=drf_status.HTTP_400_BAD_REQUEST,
    )


def _user_eval_name_error(
    cleaned_name: str | None,
    organization: Any,
    exclude_id: Any = None,
    *,
    request: Any = None,
) -> _UserEvalNameError | None:
    """Return the 400 error for an unusable user eval name, or None.

    Shared by create-v2 and update so both answer a bad name with the same
    specific message instead of failing later in EvalTemplate.clean().
    ``exclude_id`` leaves the template being updated out of the
    uniqueness check.
    """
    import re

    if not cleaned_name:
        return _UserEvalNameError("Name is required.")
    if not re.match(r"^[a-z0-9_-]+$", cleaned_name):
        return _UserEvalNameError(
            "Name can only contain lowercase letters, numbers, hyphens (-), or underscores (_)."
        )
    if cleaned_name.startswith(("-", "_")) or cleaned_name.endswith(("-", "_")):
        return _UserEvalNameError(
            "Name cannot start or end with hyphens (-) or underscores (_)."
        )
    if "_-" in cleaned_name or "-_" in cleaned_name:
        return _UserEvalNameError(
            "Name cannot contain consecutive separators (_- or -_)."
        )

    org_matches = EvalTemplate.objects.filter(
        name=cleaned_name,
        organization=organization,
        deleted=False,
    )
    system_matches = EvalTemplate.no_workspace_objects.filter(
        name=cleaned_name,
        owner=OwnerChoices.SYSTEM.value,
        deleted=False,
    )
    if exclude_id is not None:
        org_matches = org_matches.exclude(id=exclude_id)
        system_matches = system_matches.exclude(id=exclude_id)
    if org_matches.exists() or system_matches.exists():
        return _UserEvalNameError(
            message=_EVAL_NAME_EXISTS_MESSAGE,
            code=ApiErrorCode.EVAL_NAME_EXISTS,
            existing_template_id=_visible_existing_eval_template_id(
                cleaned_name,
                organization,
                request=request,
                exclude_id=exclude_id,
            ),
        )
    return None


def _unused_agent_messages(
    messages: list[dict] | None, instructions: str | None
) -> str | None:
    """Why ``messages`` cannot be saved with an agent evaluation, if they hold anything.

    They belong to LLM evaluations. An agent judge reads only the instructions, so a
    rule in a message was dropped without a word.
    """
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            continue
        if content.strip() not in (instructions or ""):
            return (
                "`messages` are only used by LLM evaluations (eval_type 'llm'). An agent "
                "evaluation reads only its `instructions`: put the text of the "
                f"{message.get('role') or 'extra'} message there."
            )
    return None


class EvalTemplateCreateV2View(APIView):
    """
    POST /model-hub/eval-templates/create-v2/

    Create a single eval template with the revamped schema.
    Supports the new scoring fields (pass_threshold, choice_scores, output_type_normalized).
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateCreateV2RequestSerializer,
        responses={
            200: EvalTemplateCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            return self.create_from_validated(request, request.validated_data)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "eval_template_create_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be created")

    def create_from_validated(self, request, data):
        """Create from fields that already passed the create serializer.

        Evaluator import calls this too, so both share one validation path.
        """
        import re

        from model_hub.types import EvalCreateRequest, EvalCreateResponse
        from model_hub.utils.scoring import (
            savable_choice_scores,
            validate_choice_scores,
            validate_pass_threshold,
        )

        try:
            # 1. Validate request
            try:
                req = EvalCreateRequest(**data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None)

            # For drafts: generate a temp name, skip validations
            is_draft = req.is_draft
            if is_draft:
                import uuid as _uuid

                cleaned_name = f"draft-{_uuid.uuid4().hex[:8]}"
            else:
                # 2-3. Validate name format and uniqueness
                cleaned_name = req.name.strip()
                name_error = _user_eval_name_error(
                    cleaned_name, organization, request=request
                )
                if name_error:
                    return _user_eval_name_error_response(name_error)

            if req.eval_type == "agent" and (
                error := _unused_agent_messages(req.messages, req.instructions)
            ):
                return self._gm.bad_request(error)

            # 4. Validate instructions/code (skip for drafts)
            if not is_draft:
                if req.eval_type == "code":
                    if not req.code:
                        return self._gm.bad_request(
                            "Code is required for code-type evaluations."
                        )
                else:
                    variable_pattern = r"\{\{\s*[^{}]+?\s*\}\}"
                    has_data_injection = (
                        (
                            req.data_injection
                            and (
                                req.data_injection.get("full_row")
                                or req.data_injection.get("fullRow")
                                or not req.data_injection.get("variables_only", True)
                                or not req.data_injection.get("variablesOnly", True)
                            )
                        )
                        if hasattr(req, "data_injection") and req.data_injection
                        else False
                    )
                    # LLM evals can put the variable in any turn (System /
                    # User / Assistant), so scan every message body, not
                    # just req.instructions (which mirrors the System turn).
                    _prompt_texts = [req.instructions or ""]
                    if req.messages:
                        for _m in req.messages:
                            if isinstance(_m, dict):
                                _prompt_texts.append(_m.get("content", "") or "")
                    _combined_prompt = "\n".join(t for t in _prompt_texts if t)
                    uses_variable = bool(re.search(variable_pattern, _combined_prompt))
                    if not uses_variable and req.template_format == "jinja":
                        from model_hub.utils.jinja_variables import (
                            extract_jinja_variables,
                        )

                        # "{% if escalated %}" uses one without printing it.
                        uses_variable = any(map(extract_jinja_variables, _prompt_texts))
                    if (
                        _combined_prompt.strip()
                        and not uses_variable
                        and not has_data_injection
                    ):
                        return self._gm.bad_request(
                            "Instructions must contain at least one template variable "
                            "using double curly braces (e.g. {{variable_name}}), or "
                            "enable data injection to evaluate without mapping."
                        )
                    if not req.instructions:
                        logger.warning(
                            "create-v2 rejecting empty instructions; payload_keys=%s",
                            sorted((request.data or {}).keys()),
                        )
                        return self._gm.bad_request("Instructions are required.")

            from evaluations.decision_models import is_decision_model
            from model_hub.utils.jev_templates import validate_jev_template_save

            req.choice_scores = savable_choice_scores(
                req.output_type, req.choice_scores
            )

            # 5. Validate scoring fields. A Jev model reports missing choices
            # with its own typed code (validate_jev_template_save below); the
            # scores themselves are checked the same for every model.
            if req.output_type == "deterministic":
                if not req.choice_scores:
                    if not is_decision_model(req.model):
                        return self._gm.bad_request(
                            "choice_scores is required when output_type is 'deterministic'."
                        )
                else:
                    errors = validate_choice_scores(req.choice_scores)
                    if errors:
                        return self._gm.bad_request("; ".join(errors))

            threshold_errors = validate_pass_threshold(req.pass_threshold)
            if threshold_errors:
                return self._gm.bad_request("; ".join(threshold_errors))

            # 6. Build config (backward-compatible format)
            # Must match what prepare_user_eval_config produces so the
            # existing eval runner can execute this template.
            output_map = {
                "pass_fail": "Pass/Fail",
                "percentage": "score",
                "deterministic": "choices",
            }
            output_value = output_map.get(req.output_type, "Pass/Fail")

            # Single source of truth for template format
            template_format = getattr(req, "template_format", "mustache")

            # Extract required_keys from instructions (shared).
            # Auto-context roots (row / span / trace / session) and their
            # dotted descendants are NOT user-mappable variables — they are
            # resolved at runtime from the current row / span / trace /
            # session. Strip them from required_keys and auto-enable the
            # matching data_injection flags so the template saves without
            # needing a manual mapping.
            _AUTO_CTX_ROOTS = {"row", "span", "trace", "session", "call"}
            _AUTO_CTX_ROOT_TO_FLAG = {
                "row": "full_row",
                "span": "span_context",
                "trace": "trace_context",
                "session": "session_context",
                "call": "call_context",
            }
            # Collect text from instructions + all messages for variable extraction
            _all_text = [req.instructions or ""]
            if req.messages:
                for msg in req.messages:
                    _all_text.append(msg.get("content", ""))
            _combined_text = "\n".join(t for t in _all_text if t)

            if template_format == "jinja":
                from model_hub.utils.jinja_variables import extract_jinja_variables

                variables = []
                for t in _all_text:
                    if t.strip():
                        variables.extend(extract_jinja_variables(t))
                variables = list(dict.fromkeys(variables))
            else:
                variables = re.findall(r"\{\{\s*([^{}]+?)\s*\}\}", _combined_text)
                variables = [v.strip() for v in variables]
            _auto_flags_from_instructions: dict = {}
            _filtered_vars = []
            for v in variables:
                head = v.split(".", 1)[0].strip()
                if head in _AUTO_CTX_ROOTS:
                    _auto_flags_from_instructions[_AUTO_CTX_ROOT_TO_FLAG[head]] = True
                else:
                    _filtered_vars.append(v)
            # In the order of the instructions: a set has another one in every process.
            required_keys = list(dict.fromkeys(_filtered_vars))

            # Build choices (shared)
            if req.choice_scores:
                choices_list = list(req.choice_scores.keys())
                choices_map = {
                    k: "pass" if v >= 0.7 else ("neutral" if v >= 0.3 else "fail")
                    for k, v in req.choice_scores.items()
                }
            elif req.output_type == "pass_fail":
                choices_list = ["Passed", "Failed"]
                choices_map = {}
            else:
                choices_list = []
                choices_map = {}

            config: dict[str, Any]
            if req.eval_type == "code":
                from model_hub.utils.code_eval_signature import (
                    derive_function_params_schema,
                )

                code_language = req.code_language or "python"
                code_params_schema = derive_function_params_schema(
                    req.code, code_language
                )
                config = {
                    "output": output_value,
                    "eval_type_id": "CustomCodeEval",
                    "code": req.code,
                    "language": code_language,
                    # Row variables come from the live-parsed signature in the
                    # picker; shared mapping validators read this list, so a
                    # code eval keeps declaring none.
                    "required_keys": [],
                    "custom_eval": True,
                    # Keep cross-type restore from leaking stale FE state.
                    "few_shot_examples": [],
                }
                if code_params_schema:
                    config["function_params_schema"] = code_params_schema
                criteria = req.code or ""
                if choices_list:
                    config["choices"] = choices_list
                if req.multi_choice:
                    config["multi_choice"] = True

            elif req.eval_type == "agent":
                # Merge auto-detected context flags with any explicit
                # data_injection the caller set. Auto-detected flags win
                # (they reflect what the prompt actually references).
                _merged_data_injection = dict(
                    req.data_injection or {"variables_only": True}
                )
                if _auto_flags_from_instructions:
                    _merged_data_injection.update(_auto_flags_from_instructions)
                    # If any auto-context root was referenced, the template
                    # is no longer variables-only (it also consumes row /
                    # span / trace / session), so clear the flag.
                    _merged_data_injection.pop("variables_only", None)
                    _merged_data_injection.pop("variablesOnly", None)

                config = {
                    "output": output_value,
                    "eval_type_id": "AgentEvaluator",
                    "required_keys": required_keys,
                    "rule_prompt": req.instructions,
                    "custom_eval": True,
                    "check_internet": req.check_internet,
                    "agent_mode": req.mode or "agent",
                    "model": req.model,
                    "tools": req.tools or {},
                    "knowledge_bases": req.knowledge_bases or [],
                    "data_injection": _merged_data_injection,
                    "summary": req.summary or {"type": "concise"},
                    "instructions": req.instructions,
                    # Always set the key — missing key leaks prior version's FE state.
                    "few_shot_examples": req.few_shot_examples or [],
                }
                # FE form-load reads labels from config_snapshot.
                if choices_list:
                    config["choices"] = choices_list
                if choices_map:
                    config["choices_map"] = choices_map
                    config["multi_choice"] = req.multi_choice
                criteria = req.instructions

            else:
                # LLM-as-a-judge (default)
                # Build system_prompt from messages if provided
                system_prompt = None
                if req.messages:
                    sys_msgs = [m for m in req.messages if m.get("role") == "system"]
                    if sys_msgs:
                        system_prompt = sys_msgs[0].get("content", "")

                config = {
                    "output": output_value,
                    "eval_type_id": "CustomPromptEvaluator",
                    "required_keys": required_keys,
                    "rule_prompt": req.instructions,
                    "system_prompt": system_prompt,
                    "custom_eval": True,
                    "check_internet": req.check_internet,
                }
                # Store full message chain if provided
                if req.messages and len(req.messages) > 1:
                    config["messages"] = req.messages
                # Always set the key — missing key leaks prior version's FE state.
                config["few_shot_examples"] = req.few_shot_examples or []
                if choices_list:
                    config["choices"] = choices_list
                if choices_map:
                    config["choices_map"] = choices_map
                    config["multi_choice"] = req.multi_choice
                criteria = req.instructions

            # Store template_format in config
            config["template_format"] = template_format

            if req.eval_type != "code":
                merged_model_params = _merge_template_model_params(
                    None,
                    model_params=req.model_params,
                    reasoning_effort=req.reasoning_effort,
                    model_params_provided=req.model_params is not None,
                    reasoning_effort_provided=req.reasoning_effort is not None,
                )
                if merged_model_params:
                    config["model_params"] = merged_model_params

            # Mirror into config — FE form-load reads from config_snapshot.
            config["pass_threshold"] = req.pass_threshold
            config["choice_scores"] = req.choice_scores
            config["error_localizer_enabled"] = bool(req.error_localizer_enabled)

            if is_decision_model(req.model) or "jev_mapping" in request.validated_data:
                if "jev_mapping" in request.validated_data:
                    config["jev_mapping"] = req.jev_mapping
                for key in (
                    "tools",
                    "knowledge_bases",
                    "data_injection",
                    "input_data_types",
                ):
                    value = getattr(req, key, None)
                    if value is not None:
                        config[key] = value
                if req.mode is not None:
                    config["agent_mode"] = req.mode
                if req.few_shot_examples:
                    config["few_shot_examples"] = req.few_shot_examples
                if req.messages:
                    config["messages"] = req.messages
            if error := llm_context_error(config):
                return self._gm.bad_request(error)
            jev_error = validate_jev_template_save(
                config,
                model=req.model,
                mapping_provided="jev_mapping" in request.validated_data,
                choice_scores=req.choice_scores,
                multi_choice=req.multi_choice,
            )
            if jev_error is not None:
                return jev_error

            from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
            from model_hub.utils.eval_knowledge_base import (
                validate_eval_config_knowledge_bases,
                validate_eval_knowledge_base_ids,
            )

            try:
                if req.knowledge_bases:
                    validate_eval_knowledge_base_ids(
                        req.knowledge_bases,
                        organization=organization,
                        workspace=workspace,
                    )
                validate_eval_config_knowledge_bases(
                    config,
                    organization=organization,
                    workspace=workspace,
                )
            except KnowledgeBaseUnavailable as exc:
                return self._gm.bad_request(str(exc))

            # Build eval_tags — category tags only (not type)
            eval_tags = list(req.tags) if req.tags else []

            # 7. Create EvalTemplate, with its audit row in the same
            # transaction so a template never exists without one.
            with transaction.atomic():
                eval_template = EvalTemplate.objects.create(
                    name=cleaned_name,
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                    eval_type=req.eval_type,
                    eval_tags=eval_tags,
                    config=config,
                    choices=choices_list,
                    description=req.description or "",
                    criteria=criteria,
                    multi_choice=req.multi_choice,
                    proxy_agi=True,
                    visible_ui=not is_draft,
                    model=req.model,
                    # New scoring fields
                    output_type_normalized=req.output_type,
                    pass_threshold=req.pass_threshold,
                    choice_scores=req.choice_scores,
                    error_localizer_enabled=req.error_localizer_enabled,
                )
                audit_eval_template_change(
                    request,
                    eval_template,
                    eval_template_audit.CREATED,
                    organization=organization,
                    route="create-v2",
                )

            # Drafts defer V1 until first publish.
            if not is_draft:
                from model_hub.models.evals_metric import EvalTemplateVersion

                try:
                    EvalTemplateVersion.objects.create_version(
                        eval_template=eval_template,
                        prompt_messages=config.get("messages") or [],
                        config_snapshot=config,
                        criteria=criteria,
                        model=req.model,
                        user=request.user,
                        organization=organization,
                        workspace=workspace,
                        make_default=True,
                    )
                except Exception as ver_err:
                    logger.warning(f"Failed to create V1 for eval: {ver_err}")

            # 9. Return response
            response = EvalCreateResponse(
                id=str(eval_template.id),
                name=eval_template.name,
                version="V1",
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "eval_template_create_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be created")


EVALUATOR_DOCUMENT_FORMAT = "futureagi-evaluator/1"
EVALUATOR_DOCUMENT_KEYS = ("format", "name", "description", "kind", "config")
# The only config fields an exported evaluator carries, per kind. Ids,
# organization, workspace, users, keys, credentials, knowledge bases and
# tools never leave the source workspace.
EVALUATOR_CONFIG_KEYS = {
    "llm": (
        "instructions",
        "messages",
        "model",
        "output_type",
        "pass_threshold",
        "choice_scores",
        "multi_choice",
        "template_format",
        "check_internet",
    ),
    "code": (
        "code",
        "code_language",
        "output_type",
        "pass_threshold",
        "choice_scores",
    ),
}
EVALUATOR_MESSAGE_KEYS = ("role", "content")
_EXPORT_OUTPUT_TYPES = {
    "Pass/Fail": "pass_fail",
    "score": "percentage",
    "choices": "deterministic",
}
_IMPORT_NAME_ATTEMPTS = 50


def _is_choices_output(output_type, config) -> bool:
    """Whether an evaluator answers with choices. Older rows name it in config only."""
    output = str((config or {}).get("output") or "")
    return (output_type or _EXPORT_OUTPUT_TYPES.get(output)) == "deterministic"


def _export_messages(messages):
    if not isinstance(messages, list):
        return []
    return [
        {key: message.get(key) for key in EVALUATOR_MESSAGE_KEYS}
        for message in messages
        if isinstance(message, dict)
    ]


def _evaluator_document(template, version):
    """Build the portable evaluator document of a template's pinned version."""
    snapshot = version.config_snapshot or {}
    output_type = _EXPORT_OUTPUT_TYPES.get(
        str(snapshot.get("output") or ""),
        template.output_type_normalized or "pass_fail",
    )
    values = {
        "instructions": snapshot.get("rule_prompt") or version.criteria or "",
        "messages": _export_messages(
            version.prompt_messages or snapshot.get("messages")
        ),
        "model": version.model or template.model,
        "output_type": output_type,
        "pass_threshold": snapshot.get("pass_threshold", template.pass_threshold),
        "choice_scores": snapshot.get("choice_scores"),
        "multi_choice": bool(snapshot.get("multi_choice", False)),
        "template_format": snapshot.get("template_format") or "mustache",
        "check_internet": bool(snapshot.get("check_internet", False)),
        "code": snapshot.get("code") or "",
        "code_language": snapshot.get("language") or "python",
    }
    return {
        "format": EVALUATOR_DOCUMENT_FORMAT,
        "name": template.name,
        "description": template.description or "",
        "kind": template.eval_type,
        "config": {
            key: values[key] for key in EVALUATOR_CONFIG_KEYS[template.eval_type]
        },
    }


def _evaluator_document_has_variable(config):
    """The create-v2 rule: some prompt text must reference a {{variable}}."""
    import re

    texts = [config.get("instructions") or ""]
    texts += [message.get("content") or "" for message in config.get("messages") or []]
    return any(
        isinstance(text, str) and re.search(r"\{\{\s*[^{}]+?\s*\}\}", text)
        for text in texts
    )


def _evaluator_document_error(document):
    """Strict shape check of an evaluator document; None when it is valid."""
    if not isinstance(document, dict):
        return "The evaluator document must be a JSON object."
    unknown = sorted(set(document) - set(EVALUATOR_DOCUMENT_KEYS))
    if unknown:
        return f"Unknown fields: {', '.join(unknown)}."
    missing = [key for key in EVALUATOR_DOCUMENT_KEYS if key not in document]
    if missing:
        return f"Missing fields: {', '.join(missing)}."
    if document["format"] != EVALUATOR_DOCUMENT_FORMAT:
        return f"format must be exactly '{EVALUATOR_DOCUMENT_FORMAT}'."
    if not isinstance(document["kind"], str) or (
        document["kind"] not in EVALUATOR_CONFIG_KEYS
    ):
        return f"kind must be one of: {', '.join(EVALUATOR_CONFIG_KEYS)}."
    if not isinstance(document["name"], str):
        return "name must be a string."
    if document["description"] is not None and not isinstance(
        document["description"], str
    ):
        return "description must be a string."
    config = document["config"]
    if not isinstance(config, dict):
        return "config must be a JSON object."
    unknown = sorted(set(config) - set(EVALUATOR_CONFIG_KEYS[document["kind"]]))
    if unknown:
        return f"Unknown config fields: {', '.join(unknown)}."
    messages = config.get("messages")
    if messages is not None:
        if not isinstance(messages, list) or not all(
            isinstance(message, dict) for message in messages
        ):
            return "config.messages must be a list of objects."
        for message in messages:
            unknown = sorted(set(message) - set(EVALUATOR_MESSAGE_KEYS))
            if unknown:
                return f"Unknown message fields: {', '.join(unknown)}."
    return None


def _imported_eval_name(name, organization):
    """The document name, or the first free '-imported' variant of it."""
    name_error = _user_eval_name_error(name, organization)
    if name_error is None or name_error.code != ApiErrorCode.EVAL_NAME_EXISTS:
        return name
    for attempt in range(1, _IMPORT_NAME_ATTEMPTS + 1):
        suffix = "-imported" if attempt == 1 else f"-imported-{attempt}"
        candidate = f"{name}{suffix}"
        candidate_error = _user_eval_name_error(candidate, organization)
        if (
            candidate_error is None
            or candidate_error.code != ApiErrorCode.EVAL_NAME_EXISTS
        ):
            return candidate
    return name


class EvalTemplateExportView(APIView):
    """
    GET /model-hub/eval-templates/<id>/export/

    The template's pinned version as a portable evaluator document.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: EvaluatorExportResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalTemplateVersion

        organization = _request_organization(request)
        if organization is None:
            return self._gm.forbidden_response("Organization context is required.")

        try:
            template = _get_accessible_eval_template_for_request(template_id, request)
        except EvalTemplate.DoesNotExist:
            return self._gm.not_found("Eval template not found.")

        if (template.template_type or "single") != "single" or (
            template.eval_type not in EVALUATOR_CONFIG_KEYS
        ):
            return self._gm.bad_request(
                "Only single LLM and code evaluators can be exported."
            )
        version = EvalTemplateVersion.objects.get_default(template)
        if version is None:
            return self._gm.bad_request("This evaluator has no published version.")
        document = _evaluator_document(template, version)
        if document["kind"] == "llm" and not _evaluator_document_has_variable(
            document["config"]
        ):
            # Create keeps no data injection for such a template, so its
            # document could not be imported back.
            return self._gm.bad_request(
                "Only evaluators whose prompt uses a {{variable}} can be exported."
            )
        return self._gm.success_response(document)


class EvalTemplateImportView(APIView):
    """
    POST /model-hub/eval-templates/import/

    Create a new template and its first version in the caller's workspace
    from an exported evaluator document, through the create-v2 validation.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        EvaluatorDocumentSerializer,
        strict_request_validation=False,
        responses={
            200: EvalTemplateCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        document = request.data
        error = _evaluator_document_error(document)
        if error:
            return self._gm.bad_request(error)

        organization = _request_organization(request)
        if organization is None:
            return self._gm.forbidden_response("Organization context is required.")
        payload = {
            key: value for key, value in document["config"].items() if value is not None
        }
        payload.update(
            {
                "name": _imported_eval_name(document["name"].strip(), organization),
                "description": document["description"] or "",
                "eval_type": document["kind"],
            }
        )
        serializer = EvalTemplateCreateV2RequestSerializer(data=payload)
        if not serializer.is_valid():
            return self._gm.bad_request(serializer.errors)
        return EvalTemplateCreateV2View().create_from_validated(
            request, serializer.validated_data
        )


class EvalTemplateDetailView(APIView):
    """
    GET /model-hub/eval-templates/<id>/detail/

    Fetch a single eval template with all revamped fields.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        field_inspectors=[EvalTemplateChoicesInspector],
        responses={
            200: EvalTemplateDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, template_id, *args, **kwargs):
        from model_hub.types import EvalDetailResponse
        from model_hub.utils.eval_list import (
            derive_eval_type,
            derive_output_type,
            get_created_by_name,
        )

        try:
            # System evals are visible to all; user evals only to the caller's
            # organization and active workspace.
            try:
                template: EvalTemplate = _get_accessible_eval_template_for_request(
                    template_id, request
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found.")

            # Get actual version info
            from model_hub.models.evals_metric import EvalTemplateVersion
            from model_hub.services.eval_template_as_of import (
                COMPOSITE,
                counts_as_differing,
                differing_graded_fields,
            )

            version_count = EvalTemplateVersion.objects.filter(
                eval_template=template
            ).count()
            default_version = EvalTemplateVersion.objects.get_default(template)
            # Drafts have no version row; show "V1" placeholder.
            current_version_num = (
                default_version.version_number if default_version else 1
            )
            has_unsaved_changes = (
                counts_as_differing(differing_graded_fields(template, default_version))
                if (
                    template.owner == OwnerChoices.USER.value
                    and template.template_type != COMPOSITE
                    and default_version is not None
                )
                else False
            )

            # Detail should reflect current template state.
            # Version snapshots are immutable and available in /versions.
            config = template.config or (
                default_version.config_snapshot if default_version else {}
            )
            detail_criteria = template.criteria or (
                default_version.criteria if default_version else ""
            )
            # Turing is oss_locked: off-cloud deployments without it must not
            # be handed a model they'd get 402'd on. Leave it unset instead.
            from tfc.ee_gates import _turing_denied_off_cloud

            fallback_model = None if _turing_denied_off_cloud() else "turing_large"
            detail_model = template.model or (
                default_version.model if default_version else fallback_model
            )

            # Normalize legacy short model names to full turing_* values
            _legacy_model_map = {
                "small": "turing_small",
                "large": "turing_large",
                "flash": "turing_flash",
            }
            if detail_model in _legacy_model_map:
                detail_model = _legacy_model_map[detail_model]

            detail_model_params, detail_reasoning_effort = _extract_detail_model_params(
                config
            )

            response = EvalDetailResponse(
                id=str(template.id),
                name=template.name,
                description=template.description or "",
                template_type=template.template_type or "single",
                eval_type=derive_eval_type(template),
                instructions=detail_criteria,
                model=detail_model,
                jev_mapping=config.get("jev_mapping"),
                output_type=(
                    template.output_type_normalized
                    if template.output_type_normalized
                    else derive_output_type(template)
                ),
                pass_threshold=(
                    template.pass_threshold
                    if template.pass_threshold is not None
                    else 0.5
                ),
                choice_scores=template.choice_scores,
                choices=template.choices,
                multi_choice=bool(
                    getattr(template, "multi_choice", False)
                    or config.get("multi_choice", False)
                ),
                code=(
                    (config.get("code") or None)
                    if derive_eval_type(template) == "code"
                    else None
                ),
                code_language=config.get("language")
                or config.get("code_language")
                or "python",
                required_keys=config.get("required_keys") or [],
                owner=(
                    "system" if template.owner == OwnerChoices.SYSTEM.value else "user"
                ),
                created_by_name=get_created_by_name(template),
                version_count=max(version_count, 1),
                current_version=(
                    f"V{current_version_num}" if current_version_num > 0 else "V1"
                ),
                has_unsaved_changes=has_unsaved_changes,
                tags=template.eval_tags or [],
                check_internet=config.get("check_internet", False),
                error_localizer_enabled=template.error_localizer_enabled,
                template_format=(template.config or {}).get(
                    "template_format", "mustache"
                ),
                model_params=detail_model_params,
                reasoning_effort=detail_reasoning_effort,
                aggregation_enabled=template.aggregation_enabled,
                aggregation_function=template.aggregation_function,
                composite_child_axis=template.composite_child_axis or "",
                config=config_for_reader(config, request),
                created_at=(
                    template.created_at.isoformat() if template.created_at else ""
                ),
                updated_at=(
                    template.updated_at.isoformat() if template.updated_at else ""
                ),
            )
            result = response.model_dump()
            if getattr(request, "mcp_response", False) and result["config"]:
                # The instructions and the code are in the answer once already.
                shown = {result["instructions"], result["code"]} - {None, ""}
                if result["instructions"] == result["code"]:
                    result["instructions"] = ""
                result["config"] = {
                    key: value
                    for key, value in result["config"].items()
                    if not (isinstance(value, str) and value in shown)
                }
            return self._gm.success_response(result)

        except Exception as exc:
            logger.exception(
                "eval_template_detail_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be loaded")


_NON_GRADED_UPDATE_KEYS = frozenset(
    {"name", "description", "tags", "publish", "is_draft"}
)
_COMPOSITE_SINGLE_UPDATE_REFUSAL = (
    "Composite evaluators cannot be updated on this route. "
    "Update them through the composite evaluator endpoint instead."
)
_REMOTE_CHILD_REFUSAL = "Remote scorers cannot be used as composite children."
_NULLABLE_GRADED_UPDATE_KEYS = frozenset(
    {"choice_scores", "jev_mapping", "model_params", "reasoning_effort"}
)


def _merge_template_model_params(
    existing_config: dict | None,
    *,
    model_params: dict | None,
    reasoning_effort: str | None,
    model_params_provided: bool,
    reasoning_effort_provided: bool,
) -> dict | None:
    """Merge template-level model_params and top-level reasoning_effort."""
    if model_params_provided:
        merged = dict(model_params) if isinstance(model_params, dict) else {}
    else:
        existing = (
            existing_config.get("model_params")
            if isinstance(existing_config, dict)
            else None
        )
        merged = dict(existing) if isinstance(existing, dict) else {}
        if (
            isinstance(existing_config, dict)
            and existing_config.get("reasoning_effort") is not None
            and "reasoning_effort" not in merged
        ):
            merged["reasoning_effort"] = existing_config["reasoning_effort"]
    if reasoning_effort_provided:
        if reasoning_effort is None:
            merged.pop("reasoning_effort", None)
        else:
            merged["reasoning_effort"] = reasoning_effort
    return merged or None


def _extract_detail_model_params(
    config: dict | None,
) -> tuple[dict | None, ReasoningEffortLevel | None]:
    """Extract template-level model_params and reasoning_effort for detail API."""
    from agentic_eval.core.utils.reasoning_capabilities import (
        parse_reasoning_effort,
    )

    if not isinstance(config, dict):
        return None, None
    raw_params = config.get("model_params")
    detail_model_params = (
        dict(raw_params) if isinstance(raw_params, dict) and raw_params else None
    )
    raw_effort = (
        detail_model_params.get("reasoning_effort")
        if detail_model_params is not None
        else None
    )
    if raw_effort is None:
        raw_effort = config.get("reasoning_effort")
    return detail_model_params, parse_reasoning_effort(raw_effort)


_EVAL_TYPE_ID_MAP = {
    "agent": "AgentEvaluator",
    "llm": "CustomPromptEvaluator",
    "code": "CustomCodeEval",
}


def _maybe_save_update_version(
    template: EvalTemplate,
    *,
    user,
    request_touches_graded_input: bool,
    publish: bool = False,
    is_draft: bool = False,
):
    """Save a new default version after an update when graded fields differ.

    Must run inside the same ``transaction.atomic()`` block that locks and
    saves ``template``. Copies ``template.config`` as-is without adding keys.
    """
    if is_draft or template.template_type == COMPOSITE:
        return None
    if not publish and not request_touches_graded_input:
        return None

    from model_hub.models.evals_metric import EvalTemplateVersion

    default_version = EvalTemplateVersion.objects.get_default(template)
    if default_version is None:
        should_create_version = bool(publish)
    else:
        should_create_version = request_touches_graded_input and counts_as_differing(
            differing_graded_fields(template, default_version)
        )

    if not should_create_version:
        return None

    cfg = copy.deepcopy(template.config or {})
    return EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=cfg.get("messages") or [],
        config_snapshot=cfg,
        criteria=template.criteria or "",
        model=template.model or "",
        user=user,
        organization=template.organization,
        workspace=getattr(template, "workspace", None),
        make_default=True,
    )


def _metadata_update_needs_row_lock(template: EvalTemplate) -> bool:
    """Return True when a metadata-only update may still mutate config or model.

    A code eval carrying a decision model or mapping is repaired in-place by
    ``drop_jev_model_from_code_eval``, and a decision-model template runs
    ``validate_jev_template_save`` which writes ``config['jev_mapping']``.
    """
    from evaluations.decision_models import is_decision_model

    cfg = template.config if isinstance(template.config, dict) else {}
    if cfg.get("eval_type_id") == "CustomCodeEval" and (
        is_decision_model(template.model)
        or is_decision_model(cfg.get("model"))
        or "jev_mapping" in cfg
    ):
        return True
    return is_decision_model(template.model) or is_decision_model(cfg.get("model"))


class EvalTemplateUpdateView(APIView):
    """
    PUT /model-hub/eval-templates/<id>/update/

    Update an eval template. Only user-owned templates can be updated.
    Composite evaluators return 400 and must use PATCH /model-hub/eval-templates/<id>/composite/.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateUpdateV2RequestSerializer,
        responses={
            200: EvalTemplateUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def put(self, request, template_id, *args, **kwargs):
        import re

        from evaluations.decision_models import is_decision_model
        from model_hub.types import EvalUpdateRequest, EvalUpdateResponse
        from model_hub.utils.scoring import (
            choice_label_error,
            savable_choice_scores,
            validate_choice_scores,
            validate_pass_threshold,
        )

        try:
            try:
                req = EvalUpdateRequest(**request.validated_data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            if req.is_draft and req.publish:
                return self._gm.bad_request(
                    "Cannot set both is_draft and publish on the same update."
                )

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            request_touches_graded_input = any(
                key not in _NON_GRADED_UPDATE_KEYS
                and (value is not None or key in _NULLABLE_GRADED_UPDATE_KEYS)
                for key, value in request.validated_data.items()
            )
            needs_row_lock = bool(req.publish) or request_touches_graded_input

            with transaction.atomic():
                if needs_row_lock:
                    # Verify workspace-scoped visibility before locking through
                    # no_workspace_objects (Postgres rejects SELECT FOR UPDATE on
                    # the nullable side of BaseModelManager's workspace LEFT JOIN).
                    row = (
                        EvalTemplate.objects.filter(
                            id=template_id,
                            organization=organization,
                            owner=OwnerChoices.USER.value,
                            deleted=False,
                        )
                        .values("template_type")
                        .first()
                    )
                    if row is None:
                        return self._gm.not_found(
                            "Eval template not found or cannot be edited (system templates are read-only)."
                        )
                    if row["template_type"] == COMPOSITE:
                        return self._gm.bad_request(_COMPOSITE_SINGLE_UPDATE_REFUSAL)
                    try:
                        template = (
                            EvalTemplate.no_workspace_objects.select_for_update().get(
                                id=template_id,
                                organization=organization,
                                owner=OwnerChoices.USER.value,
                                deleted=False,
                            )
                        )
                    except EvalTemplate.DoesNotExist:
                        return self._gm.not_found(
                            "Eval template not found or cannot be edited (system templates are read-only)."
                        )
                else:
                    try:
                        # Metadata-only updates never touch config or versions;
                        # select_related keeps the fetch to a single query.
                        template = EvalTemplate.objects.select_related(
                            "organization", "workspace"
                        ).get(
                            id=template_id,
                            organization=organization,
                            owner=OwnerChoices.USER.value,
                            deleted=False,
                        )
                    except EvalTemplate.DoesNotExist:
                        return self._gm.not_found(
                            "Eval template not found or cannot be edited (system templates are read-only)."
                        )

                    if template.template_type == COMPOSITE:
                        return self._gm.bad_request(_COMPOSITE_SINGLE_UPDATE_REFUSAL)

                    if _metadata_update_needs_row_lock(template):
                        try:
                            template = EvalTemplate.no_workspace_objects.select_for_update().get(
                                id=template_id,
                                organization=organization,
                                owner=OwnerChoices.USER.value,
                                deleted=False,
                            )
                        except EvalTemplate.DoesNotExist:
                            return self._gm.not_found(
                                "Eval template not found or cannot be edited (system templates are read-only)."
                            )

                # Snapshot for update_fields diffing at save() below.
                # deepcopy so in-place JSONField mutations (template.config[...] = ...)
                # register as changes; a shallow reference would alias the same dict.
                _original_field_values = {
                    f.attname: copy.deepcopy(getattr(template, f.attname))
                    for f in template._meta.concrete_fields
                }
                _content_before = content_sha256(template)

                # Update fields if provided
                # Skip the validation + uniqueness scan when the name is unchanged;
                # autosave otherwise fires the collision query on every keystroke.
                # Same name rules as create-v2, so a bad name is a specific 400
                # here instead of a ValidationError from EvalTemplate.clean().
                if req.name is not None and req.name.strip() != template.name:
                    cleaned = req.name.strip()
                    name_error = _user_eval_name_error(
                        cleaned, organization, exclude_id=template.id, request=request
                    )
                    if name_error:
                        return _user_eval_name_error_response(name_error)
                    template.name = cleaned

                # Single source of truth for template format
                template_format = req.template_format or (template.config or {}).get(
                    "template_format", "mustache"
                )

                if req.instructions is not None:
                    effective_eval_type_id: str | None
                    if req.eval_type is not None:
                        effective_eval_type_id = _EVAL_TYPE_ID_MAP[req.eval_type]
                        effective_is_code = req.eval_type == "code"
                    elif req.code is not None:
                        effective_eval_type_id = "CustomCodeEval"
                        effective_is_code = True
                    else:
                        effective_eval_type_id = (template.config or {}).get(
                            "eval_type_id"
                        )
                        effective_is_code = (
                            template.eval_type == "code"
                            or effective_eval_type_id == "CustomCodeEval"
                        )
                    _msgs = (
                        req.messages
                        if req.messages is not None
                        else (template.config or {}).get("messages") or []
                    )
                    if not req.instructions.strip():
                        if effective_eval_type_id == "DeterministicEvaluator":
                            return self._gm.bad_request(
                                "Evaluation criteria (rule_prompt) are required. Add grading instructions."
                            )
                        if not effective_is_code and not any(
                            isinstance(msg, dict)
                            and isinstance(msg.get("content"), str)
                            and msg["content"].strip()
                            for msg in _msgs
                        ):
                            return self._gm.bad_request(
                                "Instructions or at least one non-empty message prompt is required."
                            )

                    # For code evals, `criteria` stores the Python/JS code — don't
                    # overwrite it with LLM prompt instructions.
                    if (template.config or {}).get("eval_type_id") != "CustomCodeEval":
                        template.criteria = req.instructions
                    # Update backward-compat config fields.
                    # Use the same regex as CREATE (any {{...}}) and strip
                    # auto-context roots (row/span/trace/session) from
                    # required_keys, merging the matching data_injection flags
                    # into the stored config.
                    _AUTO_CTX_ROOTS = {"row", "span", "trace", "session", "call"}
                    _AUTO_CTX_ROOT_TO_FLAG = {
                        "row": "full_row",
                        "span": "span_context",
                        "trace": "trace_context",
                        "session": "session_context",
                        "call": "call_context",
                    }
                    # Collect text from instructions + all messages
                    _all_text = [req.instructions or ""]
                    if _msgs:
                        for msg in _msgs:
                            if isinstance(msg, dict) and isinstance(
                                msg.get("content"), str
                            ):
                                _all_text.append(msg["content"])
                    _combined_text = "\n".join(t for t in _all_text if t)

                    if template_format == "jinja":
                        from model_hub.utils.jinja_variables import (
                            extract_jinja_variables,
                        )

                        _raw_vars = []
                        for t in _all_text:
                            if t.strip():
                                _raw_vars.extend(extract_jinja_variables(t))
                        _raw_vars = list(set(_raw_vars))
                    else:
                        _raw_vars = re.findall(
                            r"\{\{\s*([^{}]+?)\s*\}\}", _combined_text
                        )
                        _raw_vars = [v.strip() for v in _raw_vars]
                    _auto_flags: dict = {}
                    _filtered: list = []
                    for v in _raw_vars:
                        head = v.split(".", 1)[0].strip()
                        if head in _AUTO_CTX_ROOTS and (
                            declared := declared_llm_input(template.config, v)
                        ):
                            _filtered.append(declared)
                        elif head in _AUTO_CTX_ROOTS:
                            _auto_flags[_AUTO_CTX_ROOT_TO_FLAG[head]] = True
                        else:
                            _filtered.append(v)

                    if template.config is None:
                        template.config = {}
                    extracted_keys = set(_filtered)
                    stored_keys = template.config.get("required_keys")
                    keep_stored_keys = (stored_keys is None and not extracted_keys) or (
                        isinstance(stored_keys, list)
                        and set(stored_keys) == extracted_keys
                    )
                    if not keep_stored_keys:
                        template.config["required_keys"] = sorted(extracted_keys)
                    template.config = with_instructions(
                        template.config, req.instructions
                    )
                    if _auto_flags:
                        di = template.config.get("data_injection") or {}
                        di.update(_auto_flags)
                        # Any auto-context root means the template is no
                        # longer variables-only.
                        di.pop("variables_only", None)
                        di.pop("variablesOnly", None)
                        template.config["data_injection"] = di

                if req.model is not None and (
                    req.model != template.model or "model" in (template.config or {})
                ):
                    template.model = req.model
                    if template.config is None:
                        template.config = {}
                    template.config["model"] = req.model

                if req.output_type is not None:
                    template.output_type_normalized = req.output_type
                    output_map = {
                        "pass_fail": "Pass/Fail",
                        "percentage": "score",
                        "deterministic": "choices",
                    }
                    if template.config is None:
                        template.config = {}
                    template.config["output"] = output_map.get(
                        req.output_type, "Pass/Fail"
                    )
                    # Only pass_fail owns choices here; other types manage their
                    # own labels via choice_scores below.
                    if req.output_type == "pass_fail":
                        template.config["choices"] = ["Passed", "Failed"]
                        template.choices = ["Passed", "Failed"]
                        template.config.pop("choices_map", None)
                        template.config.pop("multi_choice", None)

                if req.pass_threshold is not None:
                    errors = validate_pass_threshold(req.pass_threshold)
                    if errors:
                        return self._gm.bad_request("; ".join(errors))
                    template.pass_threshold = req.pass_threshold
                    if template.config is None:
                        template.config = {}
                    template.config["pass_threshold"] = req.pass_threshold

                if "choice_scores" in request.validated_data:
                    req.choice_scores = savable_choice_scores(
                        template.output_type_normalized, req.choice_scores
                    )
                    if req.choice_scores:
                        errors = validate_choice_scores(req.choice_scores)
                        if errors:
                            return self._gm.bad_request("; ".join(errors))
                        template.choice_scores = req.choice_scores
                        # Keep the configured order of choices that stay:
                        # choice_scores read back from a JSONB column comes
                        # with its keys re-sorted, so re-saving the same scores
                        # must not reorder the template's choices.
                        kept = [
                            choice
                            for choice in (template.choices or [])
                            if isinstance(choice, str) and choice in req.choice_scores
                        ]
                        ordered_choices = kept + [
                            choice for choice in req.choice_scores if choice not in kept
                        ]
                        template.choices = ordered_choices
                        if template.config is None:
                            template.config = {}
                        template.config["choices"] = list(ordered_choices)
                        template.config["choices_map"] = {
                            k: (
                                "pass"
                                if v >= 0.7
                                else ("neutral" if v >= 0.3 else "fail")
                            )
                            for k, v in req.choice_scores.items()
                        }
                        template.config["choice_scores"] = req.choice_scores
                    else:
                        # Clear scores only; choices are owned elsewhere.
                        # FE sends choice_scores=null on every pass_fail keystroke.
                        template.choice_scores = None
                        if template.config:
                            template.config.pop("choices_map", None)
                            template.config.pop("choice_scores", None)

                if req.multi_choice is not None:
                    template.multi_choice = req.multi_choice
                    if template.config is None:
                        template.config = {}
                    template.config["multi_choice"] = req.multi_choice

                if req.description is not None:
                    template.description = req.description

                if req.tags is not None:
                    template.eval_tags = req.tags

                if req.check_internet is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["check_internet"] = req.check_internet

                # Code eval fields
                if req.code is not None:
                    if template.config is None:
                        template.config = {}
                    # Only an unpublished draft may be saved without code while
                    # it is written: an eval in use never loses its stored code.
                    if (
                        not req.code.strip()
                        and str(template.config.get("code") or "").strip()
                        and (template.visible_ui or not req.is_draft)
                    ):
                        return self._gm.bad_request(
                            "Code is required for code-type evaluations."
                        )
                    template.config["code"] = req.code
                    template.config["eval_type_id"] = "CustomCodeEval"
                    template.eval_type = "code"
                    template.criteria = req.code

                if req.code_language is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["language"] = req.code_language

                if (
                    (req.code is not None or req.code_language is not None)
                    and isinstance(template.config, dict)
                    and template.config.get("eval_type_id") == "CustomCodeEval"
                ):
                    from model_hub.utils.code_eval_signature import (
                        derive_function_params_schema,
                    )

                    code_params_schema = derive_function_params_schema(
                        template.config.get("code"),
                        template.config.get("language") or "python",
                        template.config.get("function_params_schema"),
                    )
                    # None: evaluate(...) could not be parsed; keep what is stored.
                    if code_params_schema:
                        template.config["function_params_schema"] = code_params_schema
                    elif code_params_schema is not None:
                        template.config.pop("function_params_schema", None)

                # LLM-as-a-judge fields
                if (req.eval_type or template.eval_type) == "agent" and (
                    error := _unused_agent_messages(
                        req.messages,
                        req.instructions
                        if req.instructions is not None
                        else (template.config or {}).get("rule_prompt"),
                    )
                ):
                    return self._gm.bad_request(error)
                if req.messages is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["messages"] = req.messages
                    if req.instructions is None:
                        # Recompute required_keys when only messages changed,
                        # combining existing instructions with the new messages.
                        _AUTO_CTX_ROOTS = {"row", "span", "trace", "session", "call"}
                        _AUTO_CTX_ROOT_TO_FLAG = {
                            "row": "full_row",
                            "span": "span_context",
                            "trace": "trace_context",
                            "session": "session_context",
                            "call": "call_context",
                        }
                        existing_instructions = (
                            template.config.get("rule_prompt")
                            or template.criteria
                            or ""
                        )
                        _all_text = [existing_instructions]
                        for msg in req.messages:
                            if isinstance(msg, dict) and isinstance(
                                msg.get("content"), str
                            ):
                                _all_text.append(msg["content"])
                        _combined_text = "\n".join(t for t in _all_text if t)
                        if template_format == "jinja":
                            from model_hub.utils.jinja_variables import (
                                extract_jinja_variables,
                            )

                            _raw_vars = []
                            for t in _all_text:
                                if t.strip():
                                    _raw_vars.extend(extract_jinja_variables(t))
                            _raw_vars = list(set(_raw_vars))
                        else:
                            _raw_vars = re.findall(
                                r"\{\{\s*([^{}]+?)\s*\}\}", _combined_text
                            )
                            _raw_vars = [v.strip() for v in _raw_vars]
                        _auto_flags = {}
                        _filtered = []
                        for v in _raw_vars:
                            head = v.split(".", 1)[0].strip()
                            if head in _AUTO_CTX_ROOTS and (
                                declared := declared_llm_input(template.config, v)
                            ):
                                _filtered.append(declared)
                            elif head in _AUTO_CTX_ROOTS:
                                _auto_flags[_AUTO_CTX_ROOT_TO_FLAG[head]] = True
                            else:
                                _filtered.append(v)
                        template.config["required_keys"] = sorted(set(_filtered))
                        if _auto_flags:
                            di = template.config.get("data_injection") or {}
                            di.update(_auto_flags)
                            di.pop("variables_only", None)
                            di.pop("variablesOnly", None)
                            template.config["data_injection"] = di

                if req.few_shot_examples is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["few_shot_examples"] = req.few_shot_examples

                # Agent eval fields
                if req.mode is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["agent_mode"] = req.mode

                if req.tools is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["tools"] = req.tools

                if req.knowledge_bases is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["knowledge_bases"] = req.knowledge_bases

                if req.data_injection is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["data_injection"] = req.data_injection

                if req.summary is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["summary"] = req.summary

                # eval_type change: rewrite eval_type_id so the runtime routes to
                # the correct evaluator class. Applied last so other config edits
                # above land in the same save.
                if req.eval_type is not None:
                    template.eval_type = req.eval_type
                    if template.config is None:
                        template.config = {}
                    template.config["eval_type_id"] = _EVAL_TYPE_ID_MAP[req.eval_type]

                # Error Localization (Phase 19)
                if req.error_localizer_enabled is not None:
                    template.error_localizer_enabled = req.error_localizer_enabled
                    if template.config is None:
                        template.config = {}
                    template.config["error_localizer_enabled"] = bool(
                        req.error_localizer_enabled
                    )

                if req.template_format is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["template_format"] = req.template_format

                is_code_template = (
                    template.eval_type == "code"
                    or (template.config or {}).get("eval_type_id") == "CustomCodeEval"
                )
                model_params_provided = "model_params" in request.validated_data
                reasoning_effort_provided = "reasoning_effort" in request.validated_data
                if is_code_template:
                    if isinstance(template.config, dict):
                        template.config.pop("model_params", None)
                        template.config.pop("reasoning_effort", None)
                elif model_params_provided or reasoning_effort_provided:
                    if template.config is None:
                        template.config = {}
                    merged_model_params = _merge_template_model_params(
                        template.config,
                        model_params=req.model_params,
                        reasoning_effort=req.reasoning_effort,
                        model_params_provided=model_params_provided,
                        reasoning_effort_provided=reasoning_effort_provided,
                    )
                    if merged_model_params:
                        template.config["model_params"] = merged_model_params
                    else:
                        template.config.pop("model_params", None)
                    template.config.pop("reasoning_effort", None)

                from model_hub.utils.jev_templates import (
                    drop_jev_model_from_code_eval,
                    validate_jev_template_save,
                )

                if "jev_mapping" in request.validated_data:
                    if template.config is None:
                        template.config = {}
                    template.config["jev_mapping"] = req.jev_mapping
                # A code eval runs no model: a Jev model kept from an LLM draft
                # would route it to Jev, which can't run code, and the picker that
                # could change it is hidden on the Code tab.
                drop_jev_model_from_code_eval(template)
                if req.input_data_types is not None:
                    if template.config is None:
                        template.config = {}
                    template.config["input_data_types"] = req.input_data_types
                jev_config = template.config if template.config is not None else {}
                effective_model = template.model or jev_config.get("model")
                # The request may leave the model out, so the stored one decides
                # who checks the labels: a decision model does it itself, below.
                if not is_decision_model(effective_model):
                    # A Choices evaluator never loses its choices: neither by
                    # an empty choice_scores nor by turning into one without any.
                    needs_choices = _is_choices_output(
                        template.output_type_normalized, jev_config
                    ) and (
                        "choice_scores" in request.validated_data
                        or not _is_choices_output(
                            _original_field_values.get("output_type_normalized"),
                            _original_field_values.get("config"),
                        )
                    )
                    label_error = choice_label_error(
                        template.choice_scores if needs_choices else req.choice_scores,
                        required=needs_choices,
                    )
                    if label_error:
                        return self._gm.bad_request(label_error)
                if any(
                    value is not None
                    for value in (
                        req.instructions,
                        req.messages,
                        req.template_format,
                        req.eval_type,
                    )
                ):
                    if error := llm_context_error(jev_config):
                        return self._gm.bad_request(error)
                jev_error = validate_jev_template_save(
                    jev_config,
                    model=effective_model,
                    previous_model=_original_field_values.get("model")
                    or (_original_field_values.get("config") or {}).get("model"),
                    mapping_provided="jev_mapping" in request.validated_data
                    and "jev_mapping" in jev_config,
                    choice_scores=template.choice_scores,
                    multi_choice=template.multi_choice,
                )
                if jev_error is not None:
                    return jev_error

                if req.knowledge_bases is not None:
                    from model_hub.services.knowledge_base_scope import (
                        KnowledgeBaseUnavailable,
                    )
                    from model_hub.utils.eval_knowledge_base import (
                        validate_eval_knowledge_base_ids,
                    )

                    try:
                        validate_eval_knowledge_base_ids(
                            req.knowledge_bases,
                            organization=organization,
                            workspace=getattr(request, "workspace", None),
                        )
                    except KnowledgeBaseUnavailable as exc:
                        return self._gm.bad_request(str(exc))

                # Publish draft → make visible in UI
                if req.publish:
                    template.visible_ui = True

                # Write only dirty columns; default save() rewrites the whole row.
                _dirty_fields = [
                    name
                    for name, orig in _original_field_values.items()
                    if getattr(template, name) != orig
                ]
                if _dirty_fields and "updated_at" not in _dirty_fields:
                    _dirty_fields.append("updated_at")

                if _dirty_fields:
                    template.save(update_fields=_dirty_fields)

                _maybe_save_update_version(
                    template,
                    user=request.user,
                    request_touches_graded_input=request_touches_graded_input,
                    publish=bool(req.publish),
                    is_draft=req.is_draft,
                )

                if _dirty_fields:
                    audit_eval_template_change(
                        request,
                        template,
                        eval_template_audit.UPDATED,
                        organization=organization,
                        route="update-v2",
                        content_before=_content_before,
                        changed_fields=_dirty_fields,
                    )

            response = EvalUpdateResponse(
                id=str(template.id),
                name=template.name,
                updated=True,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "eval_template_update_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be updated")


class EvalTemplateVersionListView(APIView):
    """
    GET /model-hub/eval-templates/<id>/versions/

    List all versions for an eval template.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: EvalTemplateVersionListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalTemplateVersion
        from model_hub.types import EvalVersionItem, EvalVersionListResponse

        try:
            # Verify template exists and the caller's organization and active
            # workspace can see it
            try:
                _get_accessible_eval_template_for_request(template_id, request)
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found.")
            # A version keeps its own definition, whatever type the evaluator has now.
            shorten = not reads_full_addresses(request)

            versions = (
                EvalTemplateVersion.objects.filter(eval_template_id=template_id)
                .select_related("created_by")
                .order_by("-version_number")
            )

            items = []
            for v in versions:
                created_by_name = ""
                if v.created_by:
                    created_by_name = (
                        getattr(v.created_by, "name", "") or v.created_by.email
                    )
                cs = v.config_snapshot or {}
                if shorten:
                    cs = shortened_config(cs)
                resolved = resolved_snapshot_values(v)
                items.append(
                    EvalVersionItem(
                        id=str(v.id),
                        version_number=v.version_number,
                        is_default=v.is_default,
                        criteria=v.criteria or "",
                        model=resolve_version_model(v, normalize_legacy=True),
                        config_snapshot=cs,
                        jev_mapping=cs.get("jev_mapping"),
                        created_by_name=created_by_name,
                        created_at=v.created_at.isoformat() if v.created_at else "",
                        prompt_messages=v.prompt_messages or [],
                        output_type_normalized=resolved["output_type_normalized"],
                        pass_threshold=resolved["pass_threshold"],
                        choice_scores=resolved["choice_scores"],
                        error_localizer_enabled=resolved["error_localizer_enabled"],
                        multi_choice=resolved["multi_choice"],
                        eval_tags=list(resolved["eval_tags"] or []),
                        choices=resolved["choices"],
                        choices_map=cs.get("choices_map") or cs.get("choicesMap") or {},
                        test_mapping=v.test_mapping,
                    )
                )

            response = EvalVersionListResponse(
                template_id=str(template_id),
                versions=[item.model_dump() for item in items],
                total=len(items),
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "eval_template_version_list_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request(
                "Evaluation template versions could not be loaded"
            )


class EvalTemplateVersionCreateView(APIView):
    """
    POST /model-hub/eval-templates/<id>/versions/create/

    Create a new version snapshot from the current template state.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateVersionCreateRequestSerializer,
        responses={
            200: EvalTemplateVersionResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalTemplateVersion
        from model_hub.types import CreateVersionRequest, CreateVersionResponse

        try:
            try:
                req = CreateVersionRequest(**request.validated_data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            try:
                test_mapping_update = eval_test_mapping.normalize_test_mapping(
                    req.test_mapping
                )
            except eval_test_mapping.EvalTestMappingError as exc:
                return self._gm.bad_request(str(exc))
            test_mapping_update = _drop_inaccessible_tracing_project(
                test_mapping_update, request, organization
            )

            from model_hub.utils.jev_templates import validate_jev_template_save

            with transaction.atomic():
                # Verify workspace-scoped visibility before locking through
                # no_workspace_objects (Postgres rejects SELECT FOR UPDATE on
                # the nullable side of BaseModelManager's workspace LEFT JOIN).
                if not EvalTemplate.objects.filter(
                    id=template_id,
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                    deleted=False,
                ).exists():
                    return self._gm.not_found(
                        "Eval template not found or not editable."
                    )

                try:
                    template = (
                        EvalTemplate.no_workspace_objects.select_for_update().get(
                            id=template_id,
                            organization=organization,
                            owner=OwnerChoices.USER.value,
                            deleted=False,
                        )
                    )
                except EvalTemplate.DoesNotExist:
                    return self._gm.not_found(
                        "Eval template not found or not editable."
                    )

                if template.template_type == COMPOSITE:
                    return self._gm.bad_request(
                        "Versions of a composite evaluator are created by saving the composite."
                    )

                # Use live template.config; FE-supplied snapshot is incomplete.
                effective_config = copy.deepcopy(template.config or {})
                supplied_snapshot = req.config_snapshot or {}
                try:
                    check_records = version_check_records(template, supplied_snapshot)
                except ValueError as exc:
                    return self._gm.bad_request(str(exc))
                mapping_provided = (
                    "jev_mapping" in request.validated_data
                    or "jev_mapping" in supplied_snapshot
                )
                if mapping_provided:
                    effective_config["jev_mapping"] = (
                        req.jev_mapping
                        if "jev_mapping" in request.validated_data
                        else supplied_snapshot["jev_mapping"]
                    )
                effective_model = (
                    req.model or template.model or effective_config.get("model") or ""
                )
                effective_config["model"] = effective_model
                if req.criteria:
                    # The judge runs the config's prompt, the editor shows the
                    # criteria: new criteria must reach both. A caller that
                    # names its own rule_prompt keeps that one for the judge.
                    sync_prompt_from_criteria(
                        effective_config,
                        supplied_snapshot.get("rule_prompt") or req.criteria,
                        previous_criteria=template.criteria,
                    )
                if error := llm_context_error(effective_config):
                    return self._gm.bad_request(error)
                jev_error = validate_jev_template_save(
                    effective_config,
                    model=effective_model,
                    previous_model=template.model,
                    mapping_provided=mapping_provided,
                    choice_scores=template.choice_scores,
                    multi_choice=template.multi_choice,
                )
                if jev_error is not None:
                    return jev_error

                # Test panel inputs: tabs this save carries replace the saved
                # ones; tabs it leaves out are carried from the current default.
                test_mapping_kwargs = {}
                if test_mapping_update:
                    test_mapping_kwargs["test_mapping"] = (
                        eval_test_mapping.merge_test_mapping(
                            EvalTemplateVersion.objects.current_test_mapping(template),
                            test_mapping_update,
                        )
                    )

                _content_before = content_sha256(template)
                version = EvalTemplateVersion.objects.create_version(
                    eval_template=template,
                    prompt_messages=effective_config.get("messages") or [],
                    config_snapshot={**effective_config, **check_records},
                    criteria=req.criteria or template.criteria or "",
                    model=req.model or template.model or "",
                    user=request.user,
                    organization=organization,
                    workspace=getattr(template, "workspace", None),
                    make_default=True,
                    **test_mapping_kwargs,
                )

                update_fields = _apply_version_snapshot_to_template(template, version)
                template.save(update_fields=update_fields)
                audit_eval_template_change(
                    request,
                    template,
                    eval_template_audit.UPDATED,
                    organization=organization,
                    route="version-create",
                    content_before=_content_before,
                    changed_fields=update_fields,
                    related_ids={"version_id": version.id},
                )

            response = CreateVersionResponse(
                id=str(version.id),
                version_number=version.version_number,
                is_default=version.is_default,
                test_mapping=version.test_mapping,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "eval_template_version_create_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request(
                "Evaluation template version could not be created"
            )


class SetDefaultVersionView(APIView):
    """
    PUT /model-hub/eval-templates/<id>/versions/<version_id>/set-default/

    Set a specific version as the default (active) version.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ModelHubEmptyRequestSerializer,
        responses={
            200: EvalTemplateVersionResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def put(self, request, template_id, version_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalTemplateVersion

        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            try:
                template = EvalTemplate.objects.get(
                    id=template_id,
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                    deleted=False,
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found or not editable.")

            try:
                version = EvalTemplateVersion.objects.get(
                    id=version_id, eval_template=template
                )
            except EvalTemplateVersion.DoesNotExist:
                return self._gm.not_found("Version not found.")

            if template.template_type == COMPOSITE:
                try:
                    composite_versions.set_composite_default(
                        template,
                        version,
                        organization=organization,
                        user_child_scope=_request_workspace_filter(request),
                    )
                except CompositeVersionNotRestorable as exc:
                    return self._gm.bad_request(str(exc))
            else:
                # Unset all defaults, then set this one
                with transaction.atomic():
                    remote = template.eval_type == "remote"
                    live_config = None
                    if remote:
                        # A remote scorer's credential binding is read and
                        # applied under one lock (see remote_eval.version_config).
                        template = (
                            EvalTemplate.no_workspace_objects.select_for_update().get(
                                pk=template.pk
                            )
                        )
                        live_config = copy.deepcopy(template.config)
                    _content_before = content_sha256(template)
                    EvalTemplateVersion.objects.filter(
                        eval_template=template, is_default=True
                    ).update(is_default=False)
                    version.is_default = True
                    version.save(update_fields=["is_default"])
                    # Align template state with the active default version so
                    # runtime and detail page resolve from the same config.
                    update_fields = _apply_version_snapshot_to_template(
                        template, version
                    )
                    if remote:
                        from model_hub.services.remote_eval import version_config

                        template.config = version_config(live_config, version)
                    template.save(update_fields=update_fields)
                    audit_eval_template_change(
                        request,
                        template,
                        eval_template_audit.UPDATED,
                        organization=organization,
                        route="version-set-default",
                        content_before=_content_before,
                        changed_fields=update_fields,
                        related_ids={"version_id": version.id},
                    )

            return self._gm.success_response(
                {
                    "id": str(version.id),
                    "version_number": version.version_number,
                    "is_default": True,
                }
            )

        except Exception as exc:
            logger.exception(
                "eval_template_version_activation_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request(
                "Evaluation template version could not be activated"
            )


class RestoreVersionView(APIView):
    """
    POST /model-hub/eval-templates/<id>/versions/<version_id>/restore/

    Restore a version by creating a new version with the old version's config.
    Does NOT modify the old version — creates a new one on top.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ModelHubEmptyRequestSerializer,
        responses={
            200: EvalTemplateVersionRestoreResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, template_id, version_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalTemplateVersion

        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            try:
                template = EvalTemplate.objects.get(
                    id=template_id,
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                    deleted=False,
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found or not editable.")

            try:
                source_version = EvalTemplateVersion.objects.get(
                    id=version_id, eval_template=template
                )
            except EvalTemplateVersion.DoesNotExist:
                return self._gm.not_found("Version not found.")

            if template.template_type == COMPOSITE:
                try:
                    new_version = composite_versions.restore_composite_as_new_version(
                        template,
                        source_version,
                        organization=organization,
                        user_child_scope=_request_workspace_filter(request),
                        user=request.user,
                    )
                except CompositeVersionNotRestorable as exc:
                    return self._gm.bad_request(str(exc))
            else:
                # Mirror source, align live row, promote mirror to default — atomic.
                with transaction.atomic():
                    remote = template.eval_type == "remote"
                    live_config = None
                    if remote:
                        template = (
                            EvalTemplate.no_workspace_objects.select_for_update().get(
                                pk=template.pk
                            )
                        )
                        live_config = copy.deepcopy(template.config)
                    _content_before = content_sha256(template)
                    resolved = resolved_snapshot_values(source_version)
                    new_version = EvalTemplateVersion.objects.create_version(
                        eval_template=template,
                        prompt_messages=source_version.prompt_messages or [],
                        config_snapshot=source_version.config_snapshot or {},
                        criteria=source_version.criteria or "",
                        model=resolve_version_model(source_version),
                        user=request.user,
                        organization=organization,
                        workspace=getattr(template, "workspace", None),
                        output_type_normalized=resolved["output_type_normalized"],
                        pass_threshold=resolved["pass_threshold"],
                        choice_scores=resolved["choice_scores"],
                        error_localizer_enabled=resolved["error_localizer_enabled"],
                        eval_tags=resolved["eval_tags"],
                        choices=resolved["choices"],
                        multi_choice=resolved["multi_choice"],
                        make_default=True,
                        # The restored version's own test panel inputs; a
                        # version saved before they existed keeps the current.
                        **(
                            {"test_mapping": copy.deepcopy(source_version.test_mapping)}
                            if source_version.test_mapping is not None
                            else {}
                        ),
                    )

                    EvalTemplateVersion.objects.filter(
                        eval_template=template, is_default=True
                    ).exclude(id=new_version.id).update(is_default=False)
                    if not new_version.is_default:
                        new_version.is_default = True
                        new_version.save(update_fields=["is_default"])

                    update_fields = _apply_version_snapshot_to_template(
                        template, source_version
                    )
                    if remote:
                        from model_hub.services.remote_eval import version_config

                        # The live remote config names the mirror, the version
                        # that is now active.
                        template.config = version_config(live_config, new_version)
                    template.save(update_fields=update_fields)
                    audit_eval_template_change(
                        request,
                        template,
                        eval_template_audit.UPDATED,
                        organization=organization,
                        route="version-restore",
                        content_before=_content_before,
                        changed_fields=update_fields,
                        related_ids={
                            "version_id": new_version.id,
                            "restored_from_version_id": source_version.id,
                        },
                    )

            return self._gm.success_response(
                {
                    "id": str(new_version.id),
                    "version_number": new_version.version_number,
                    "is_default": True,
                    "restored_from": source_version.version_number,
                }
            )

        except Exception as exc:
            logger.exception(
                "eval_template_version_restore_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request(
                "Evaluation template version could not be restored"
            )


def _caller_may_delete_org_level_eval_template(request, organization) -> bool:
    """Only organization Admins and Owners may delete organization-level eval templates."""
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    has_global_workspace_access = getattr(user, "has_global_workspace_access", None)
    if has_global_workspace_access is None or organization is None:
        return False
    return bool(has_global_workspace_access(organization))


def _get_accessible_eval_template(
    template_id, organization, template_type=None, *, request=None
):
    if request is not None:
        return _get_accessible_eval_template_for_request(
            template_id, request, template_type=template_type
        )
    queryset = EvalTemplate.no_workspace_objects.filter(id=template_id, deleted=False)
    if template_type:
        queryset = queryset.filter(template_type=template_type)

    scope_filter = Q(owner=OwnerChoices.SYSTEM.value)
    if organization is not None:
        scope_filter |= Q(owner=OwnerChoices.USER.value, organization=organization)
    return queryset.filter(scope_filter).get()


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


def _drop_inaccessible_tracing_project(test_mapping, request, organization):
    """Keep the saved Tracing project only when the caller can see it.

    The id is only echoed back to preselect the project picker, and the
    trace reads stay scoped to the caller, but a version must not record a
    project from another organization or workspace.
    """
    project_id = eval_test_mapping.tracing_project_id(test_mapping)
    if project_id is None:
        return test_mapping
    from tracer.models.project import Project

    visible = (
        Project.objects.filter(id=project_id, organization=organization)
        .filter(_request_workspace_filter(request))
        .exists()
    )
    if visible:
        return test_mapping
    return eval_test_mapping.without_tracing_project(test_mapping)


def _request_workspace_filter(request, field_name="workspace"):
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
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _get_accessible_eval_template_for_request(template_id, request, template_type=None):
    organization = _request_organization(request)
    queryset = EvalTemplate.no_workspace_objects.filter(id=template_id, deleted=False)
    if template_type:
        queryset = queryset.filter(template_type=template_type)

    scope_filter = Q(owner=OwnerChoices.SYSTEM.value)
    if organization is not None:
        scope_filter |= Q(
            owner=OwnerChoices.USER.value, organization=organization
        ) & _request_workspace_filter(request)
    return queryset.filter(scope_filter).get()


def _get_accessible_ground_truth(ground_truth_id, request):
    from model_hub.models.evals_metric import EvalGroundTruth

    organization = _request_organization(request)
    if organization is None:
        raise EvalGroundTruth.DoesNotExist
    return (
        EvalGroundTruth.no_workspace_objects.select_related("eval_template")
        .filter(id=ground_truth_id, deleted=False)
        .filter(
            Q(eval_template__owner=OwnerChoices.SYSTEM.value)
            | (
                Q(
                    eval_template__owner=OwnerChoices.USER.value,
                    eval_template__organization=organization,
                )
                & _request_workspace_filter(request, "eval_template__workspace")
            )
        )
        .filter(Q(organization__isnull=True) | Q(organization=organization))
        .filter(_request_workspace_filter(request))
        .get()
    )


class CompositeEvalCreateView(APIView):
    """
    POST /model-hub/eval-templates/create-composite/

    Create a composite eval from a list of existing eval template IDs.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompositeEvalCreateRequestSerializer,
        responses={
            200: CompositeEvalCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        import re

        from model_hub.models.evals_metric import CompositeEvalChild
        from model_hub.types import (
            CompositeChildItem,
            CompositeCreateRequest,
            CompositeCreateResponse,
        )
        from model_hub.utils.composite_weight_checks import check_child_weights
        from model_hub.utils.eval_list import (
            derive_eval_type,
            infer_composite_eval_type,
        )

        try:
            try:
                request_data = dict(request.validated_data)
                request_data["child_template_ids"] = [
                    str(child_id) for child_id in request_data["child_template_ids"]
                ]
                req = CompositeCreateRequest(**request_data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            # Validate name
            cleaned_name = req.name.strip()
            if not re.match(r"^[a-z0-9_-]+$", cleaned_name):
                return self._gm.bad_request(
                    "Name can only contain lowercase letters, numbers, hyphens, or underscores."
                )

            # Check uniqueness
            if EvalTemplate.objects.filter(
                name=cleaned_name, organization=organization, deleted=False
            ).exists():
                return self._gm.bad_request(
                    "An evaluation with this name already exists."
                )

            # Verify all child templates exist and are accessible
            # System evals are accessible to all; user evals must be in same org
            child_map = composite_versions.find_composite_children(
                req.child_template_ids,
                organization=organization,
                user_child_scope=_request_workspace_filter(request),
            )
            if len(child_map) != len(req.child_template_ids):
                return self._gm.bad_request(
                    "One or more child template IDs are invalid or not accessible."
                )
            children = [child_map[cid] for cid in req.child_template_ids]

            # Validate aggregation_function
            from model_hub.types import AGGREGATION_FUNCTIONS, COMPOSITE_CHILD_AXES

            if req.aggregation_function not in AGGREGATION_FUNCTIONS:
                return self._gm.bad_request(
                    f"Invalid aggregation_function. Must be one of: {', '.join(AGGREGATION_FUNCTIONS)}"
                )

            # Validate composite_child_axis (empty string = legacy/unset, skipped)
            if (
                req.composite_child_axis
                and req.composite_child_axis not in COMPOSITE_CHILD_AXES
            ):
                return self._gm.bad_request(
                    f"Invalid composite_child_axis. Must be one of: "
                    f"{', '.join(COMPOSITE_CHILD_AXES)}"
                )

            # Block nested composites
            for child in children:
                if child.template_type == "composite":
                    return self._gm.bad_request(
                        "Composite evals cannot contain other composite evals."
                    )
                if child.eval_type == "dag":
                    return self._gm.bad_request(
                        "DAG evaluations cannot be used as composite children. "
                        "Run them separately."
                    )
                if child.eval_type == "remote":
                    return self._gm.bad_request(_REMOTE_CHILD_REFUSAL)

            # Enforce homogeneity — every child must match the axis.
            # _validate_child_matches_axis is a no-op if axis is empty.
            if req.composite_child_axis:
                for child in children:
                    try:
                        _validate_child_matches_axis(child, req.composite_child_axis)
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))

            try:
                pinned_versions = (
                    _resolve_child_pinned_versions(
                        req.child_template_ids, req.child_pinned_versions
                    )
                    or {}
                )
                # The raw map: the request model has turned booleans into numbers.
                check_child_weights(
                    request.validated_data.get("child_weights"),
                    dict.fromkeys(req.child_template_ids, 1.0),
                )
            except ValueError as ve:
                return self._gm.bad_request(str(ve))

            # Create parent, child links, and initial version (V1) atomically.
            from model_hub.models.evals_metric import EvalTemplateVersion

            workspace = getattr(request, "workspace", None)
            with transaction.atomic():
                parent = EvalTemplate.objects.create(
                    name=cleaned_name,
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                    eval_tags=req.tags or [],
                    config={},
                    description=req.description or "",
                    template_type="composite",
                    eval_type=infer_composite_eval_type(
                        derive_eval_type(child) for child in children
                    ),
                    visible_ui=True,
                    aggregation_enabled=req.aggregation_enabled,
                    aggregation_function=req.aggregation_function,
                    composite_child_axis=req.composite_child_axis,
                )

                child_items = []
                new_links = []
                weights = req.child_weights or {}
                child_configs = req.child_configs or {}
                for i, child_id in enumerate(req.child_template_ids):
                    child = child_map[child_id]
                    weight = weights.get(child_id, 1.0)
                    pinned_version = pinned_versions.get(child_id)
                    child_config = child_configs.get(child_id) or {}
                    new_links.append(
                        CompositeEvalChild(
                            parent=parent,
                            child=child,
                            order=i,
                            weight=weight,
                            pinned_version=pinned_version,
                            config=child_config,
                        )
                    )
                    child_items.append(
                        CompositeChildItem(
                            child_id=str(child.id),
                            child_name=child.name,
                            order=i,
                            eval_type=derive_eval_type(child),
                            weight=weight,
                            pinned_version_id=(
                                str(pinned_version.id) if pinned_version else None
                            ),
                            pinned_version_number=(
                                pinned_version.version_number
                                if pinned_version
                                else None
                            ),
                            config=child_config,
                        )
                    )
                links = CompositeEvalChild.objects.bulk_create(new_links)

                config_snapshot = composite_versions.composite_version_snapshot(
                    parent, links
                )
                EvalTemplateVersion.objects.create_version(
                    eval_template=parent,
                    prompt_messages=[],
                    config_snapshot=config_snapshot,
                    criteria=req.description or "",
                    model="",
                    user=request.user,
                    organization=organization,
                    workspace=workspace,
                    make_default=True,
                )

            response = CompositeCreateResponse(
                id=str(parent.id),
                name=parent.name,
                aggregation_enabled=parent.aggregation_enabled,
                aggregation_function=parent.aggregation_function,
                composite_child_axis=parent.composite_child_axis,
                children=[c.model_dump() for c in child_items],
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "composite_eval_create_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Composite evaluation could not be created")


def _validate_retained_pin(child_id: str, existing_pin: Any) -> None:
    if existing_pin is not None and (
        existing_pin.deleted or str(existing_pin.eval_template_id) != child_id
    ):
        raise ValueError(
            f"Pinned version {existing_pin.id} is invalid "
            f"for child template {child_id}."
        )


def _validate_jury_seats(
    parent: EvalTemplate, child_map: dict[str, EvalTemplate]
) -> None:
    # Every run refuses a jury whose seat has no child, so a child list that
    # leaves such a seat would stop the whole composite.
    jury = (parent.config or {}).get("jury") or {}
    seat_ids = [
        seat["id"]
        for seat in jury.get("seats", [])
        if seat["kind"] == "eval" and seat["child_id"] not in child_map
    ]
    if seat_ids:
        # The app shows a message of 240 characters at most, so cut the list.
        listed = _truncate_utf16(", ".join(seat_ids), 80)
        raise ValueError(
            f"Jury seats still use an evaluation you removed: {listed}. Point each "
            "seat to another evaluation saved in this composite or remove it, save the "
            "jury, then save again."
        )


class CompositeEvalDetailView(APIView):
    """
    GET /model-hub/eval-templates/<id>/composite/

    Get composite eval detail with its children.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: CompositeEvalDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import CompositeEvalChild
        from model_hub.types import CompositeChildItem, CompositeDetailResponse
        from model_hub.utils.eval_list import derive_eval_type

        try:
            try:
                parent = _get_accessible_eval_template_for_request(
                    template_id,
                    request,
                    template_type="composite",
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Composite eval template not found.")

            children = (
                CompositeEvalChild.objects.filter(parent=parent, deleted=False)
                .select_related("child", "pinned_version")
                .order_by("order")
            )

            child_items = []
            for link in children:
                child_cfg = link.child.config or {}
                child_required = list(child_cfg.get("required_keys") or [])
                child_items.append(
                    CompositeChildItem(
                        child_id=str(link.child_id),
                        child_name=link.child.name,
                        order=link.order,
                        eval_type=derive_eval_type(link.child),
                        pinned_version_id=(
                            str(link.pinned_version_id)
                            if link.pinned_version_id
                            else None
                        ),
                        pinned_version_number=(
                            link.pinned_version.version_number
                            if link.pinned_version
                            else None
                        ),
                        weight=link.weight,
                        config=link.config or {},
                        required_keys=child_required,
                    )
                )

            response = CompositeDetailResponse(
                id=str(parent.id),
                name=parent.name,
                description=parent.description or "",
                aggregation_enabled=parent.aggregation_enabled,
                aggregation_function=parent.aggregation_function,
                composite_child_axis=parent.composite_child_axis or "",
                children=[c.model_dump() for c in child_items],
                tags=parent.eval_tags or [],
                created_at=parent.created_at.isoformat() if parent.created_at else "",
                updated_at=parent.updated_at.isoformat() if parent.updated_at else "",
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "composite_eval_detail_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Composite evaluation could not be loaded")

    @validated_request(
        request_serializer=CompositeEvalUpdateRequestSerializer,
        responses={
            200: CompositeEvalDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def patch(self, request, template_id, *args, **kwargs):
        """PATCH — partial update of a composite eval.

        Supported fields (all optional):
          name, description, tags,
          aggregation_enabled, aggregation_function,
          child_template_ids (replaces the child list),
          child_weights (map of child_id -> weight).

        Child pins merge per child: omitting child_pinned_versions, passing null or {},
        or omitting a retained child keeps its live pin; mapping a child to null or ""
        clears its pin; deleted or mismatched retained pins return 400.
        """
        import re

        from model_hub.models.evals_metric import CompositeEvalChild
        from model_hub.types import (
            AGGREGATION_FUNCTIONS,
            COMPOSITE_CHILD_AXES,
            CompositeChildItem,
            CompositeDetailResponse,
            CompositeUpdateRequest,
        )
        from model_hub.utils.composite_weight_checks import check_child_weights
        from model_hub.utils.eval_list import (
            derive_eval_type,
            infer_composite_eval_type,
        )

        try:
            try:
                request_data = dict(request.validated_data)
                if request_data.get("child_template_ids") is not None:
                    request_data["child_template_ids"] = [
                        str(child_id) for child_id in request_data["child_template_ids"]
                    ]
                req = CompositeUpdateRequest(**request_data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            # Fetch parent composite — must exist and be a composite
            try:
                parent = EvalTemplate.objects.get(
                    id=template_id,
                    deleted=False,
                    template_type="composite",
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Composite eval template not found.")

            # Only users in the same org may edit a composite
            if parent.organization_id != organization.id:
                return self._gm.not_found("Composite eval template not found.")

            from model_hub.models.evals_metric import EvalTemplateVersion

            with transaction.atomic():
                # Lock and re-read through no_workspace_objects (Postgres rejects
                # SELECT FOR UPDATE on BaseModelManager's workspace LEFT JOIN).
                try:
                    parent = (
                        EvalTemplate.no_workspace_objects.select_for_update(
                            of=("self",)
                        )
                        .select_related("organization", "workspace")
                        .get(
                            pk=parent.pk,
                            deleted=False,
                            template_type="composite",
                        )
                    )
                except EvalTemplate.DoesNotExist:
                    return self._gm.not_found("Composite eval template not found.")

                # Validate aggregation_function if provided
                if (
                    req.aggregation_function is not None
                    and req.aggregation_function not in AGGREGATION_FUNCTIONS
                ):
                    return self._gm.bad_request(
                        f"Invalid aggregation_function. Must be one of: "
                        f"{', '.join(AGGREGATION_FUNCTIONS)}"
                    )

                # Validate composite_child_axis if provided (empty string = clear/legacy)
                if (
                    req.composite_child_axis
                    and req.composite_child_axis not in COMPOSITE_CHILD_AXES
                ):
                    return self._gm.bad_request(
                        f"Invalid composite_child_axis. Must be one of: "
                        f"{', '.join(COMPOSITE_CHILD_AXES)}"
                    )

                parent_update_fields = ["updated_at"]

                # Validate & update name
                if req.name is not None:
                    cleaned_name = req.name.strip()
                    if not re.match(r"^[a-z0-9_-]+$", cleaned_name):
                        return self._gm.bad_request(
                            "Name can only contain lowercase letters, numbers, "
                            "hyphens, or underscores."
                        )
                    # Name uniqueness — exclude self
                    if (
                        EvalTemplate.objects.filter(
                            name=cleaned_name,
                            organization=organization,
                            deleted=False,
                        )
                        .exclude(id=parent.id)
                        .exists()
                    ):
                        return self._gm.bad_request(
                            "An evaluation with this name already exists."
                        )
                    parent.name = cleaned_name
                    parent_update_fields.append("name")

                # Determine the effective axis for this update.
                effective_axis = (
                    req.composite_child_axis
                    if req.composite_child_axis is not None
                    else (parent.composite_child_axis or "")
                )

                # If the axis is changing and the caller did not supply a new
                # child list, every current child must still fit the new axis.
                # Check this BEFORE mutating anything so we fail cleanly on 400.
                if (
                    req.composite_child_axis is not None
                    and req.composite_child_axis != (parent.composite_child_axis or "")
                    and req.child_template_ids is None
                ):
                    for link in (
                        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
                        .select_related("child")
                        .order_by("order")
                    ):
                        try:
                            _validate_child_matches_axis(
                                link.child, req.composite_child_axis
                            )
                        except ValueError as ve:
                            return self._gm.bad_request(
                                f"Cannot switch to '{req.composite_child_axis}' axis: {ve}"
                            )

                # Update simple fields on the locked copy
                if req.description is not None:
                    parent.description = req.description
                    parent_update_fields.append("description")
                if req.tags is not None:
                    parent.eval_tags = req.tags
                    parent_update_fields.append("eval_tags")
                if req.aggregation_enabled is not None:
                    parent.aggregation_enabled = req.aggregation_enabled
                    parent_update_fields.append("aggregation_enabled")
                if req.aggregation_function is not None:
                    parent.aggregation_function = req.aggregation_function
                    parent_update_fields.append("aggregation_function")
                if req.composite_child_axis is not None:
                    parent.composite_child_axis = req.composite_child_axis
                    parent_update_fields.append("composite_child_axis")

                # Replace child list if provided
                links: list[CompositeEvalChild]
                if req.child_template_ids is not None:
                    # Verify all child templates are accessible
                    child_map = composite_versions.find_composite_children(
                        req.child_template_ids,
                        organization=organization,
                        user_child_scope=_request_workspace_filter(request),
                    )
                    if len(child_map) != len(req.child_template_ids):
                        return self._gm.bad_request(
                            "One or more child template IDs are invalid or not accessible."
                        )
                    try:
                        _validate_jury_seats(parent, child_map)
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))
                    child_qs = [child_map[cid] for cid in req.child_template_ids]
                    # Prevent nested composites
                    for c in child_qs:
                        if c.template_type == "composite":
                            return self._gm.bad_request(
                                "Composite evals cannot contain other composite evals."
                            )
                        if c.eval_type == "dag":
                            return self._gm.bad_request(
                                "DAG evaluations cannot be used as composite children. "
                                "Run them separately."
                            )
                        if c.eval_type == "remote":
                            return self._gm.bad_request(_REMOTE_CHILD_REFUSAL)

                    # Enforce homogeneity against the effective axis
                    if effective_axis:
                        for c in child_qs:
                            try:
                                _validate_child_matches_axis(c, effective_axis)
                            except ValueError as ve:
                                return self._gm.bad_request(str(ve))

                    parent.eval_type = infer_composite_eval_type(
                        derive_eval_type(child) for child in child_qs
                    )
                    parent_update_fields.append("eval_type")
                    try:
                        # The raw map: the request model has turned booleans
                        # into numbers.
                        check_child_weights(
                            request.validated_data.get("child_weights"),
                            dict.fromkeys(req.child_template_ids, 1.0),
                        )
                        resolved_pins = _resolve_child_pinned_versions(
                            req.child_template_ids, req.child_pinned_versions
                        )
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))

                    explicit_pins = resolved_pins or {}
                    uncovered_child_ids = [
                        child_id
                        for child_id in req.child_template_ids
                        if child_id not in explicit_pins
                    ]
                    existing_pins: dict[str, EvalTemplateVersion | None] = {}
                    if uncovered_child_ids:
                        existing_pins = {
                            str(link.child_id): link.pinned_version
                            for link in CompositeEvalChild.objects.filter(
                                parent=parent,
                                deleted=False,
                                child_id__in=uncovered_child_ids,
                            ).select_related("pinned_version")
                        }
                        try:
                            for child_id in uncovered_child_ids:
                                _validate_retained_pin(
                                    child_id, existing_pins.get(child_id)
                                )
                        except ValueError as ve:
                            return self._gm.bad_request(str(ve))

                    effective_pins = {
                        child_id: (
                            explicit_pins[child_id]
                            if child_id in explicit_pins
                            else existing_pins.get(child_id)
                        )
                        for child_id in req.child_template_ids
                    }

                    # Soft-delete existing children links, then recreate
                    CompositeEvalChild.objects.filter(
                        parent=parent, deleted=False
                    ).update(deleted=True)

                    weights = req.child_weights or {}
                    child_configs = req.child_configs or {}
                    links = CompositeEvalChild.objects.bulk_create(
                        [
                            CompositeEvalChild(
                                parent=parent,
                                child=child_map[child_id],
                                order=i,
                                weight=weights.get(child_id, 1.0),
                                pinned_version=effective_pins.get(child_id),
                                config=child_configs.get(child_id) or {},
                            )
                            for i, child_id in enumerate(req.child_template_ids)
                        ]
                    )
                elif (
                    req.child_weights is not None
                    or req.child_pinned_versions is not None
                    or req.child_configs is not None
                ):
                    existing_links = list(
                        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
                        .select_related("child", "pinned_version")
                        .order_by("order")
                    )
                    try:
                        check_child_weights(
                            request.validated_data.get("child_weights"),
                            {
                                str(link.child_id): link.weight
                                for link in existing_links
                            },
                        )
                        pinned_versions = _resolve_child_pinned_versions(
                            [str(link.child_id) for link in existing_links],
                            req.child_pinned_versions,
                        )
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))

                    explicit_pins = pinned_versions or {}
                    try:
                        for link in existing_links:
                            cid = str(link.child_id)
                            if cid not in explicit_pins:
                                _validate_retained_pin(cid, link.pinned_version)
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))

                    changed_links: list[CompositeEvalChild] = []
                    update_fields: set[str] = set()
                    for link in existing_links:
                        cid = str(link.child_id)
                        changed = False
                        if req.child_weights is not None and cid in req.child_weights:
                            link.weight = req.child_weights[cid]
                            update_fields.add("weight")
                            changed = True
                        if pinned_versions is not None and cid in pinned_versions:
                            link.pinned_version = pinned_versions.get(cid)
                            update_fields.add("pinned_version")
                            changed = True
                        if req.child_configs is not None and cid in req.child_configs:
                            link.config = req.child_configs[cid] or {}
                            update_fields.add("config")
                            changed = True
                        if changed:
                            changed_links.append(link)
                    if changed_links:
                        CompositeEvalChild.objects.bulk_update(
                            changed_links, sorted(update_fields)
                        )
                    links = existing_links
                else:
                    links = list(
                        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
                        .select_related("child", "pinned_version")
                        .order_by("order")
                    )
                    try:
                        for link in links:
                            _validate_retained_pin(
                                str(link.child_id), link.pinned_version
                            )
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))

                parent.save(update_fields=parent_update_fields)

                config_snapshot = composite_versions.composite_version_snapshot(
                    parent, links
                )
                workspace = getattr(parent, "workspace", None)
                new_version = EvalTemplateVersion.objects.create_version(
                    eval_template=parent,
                    config_snapshot=config_snapshot,
                    criteria=parent.description or "",
                    model="",
                    user=request.user,
                    organization=organization,
                    workspace=workspace,
                    make_default=True,
                )
            child_items = [
                CompositeChildItem(
                    child_id=str(link.child_id),
                    child_name=link.child.name,
                    order=link.order,
                    eval_type=derive_eval_type(link.child),
                    pinned_version_id=(
                        str(link.pinned_version_id) if link.pinned_version_id else None
                    ),
                    pinned_version_number=(
                        link.pinned_version.version_number
                        if link.pinned_version
                        else None
                    ),
                    weight=link.weight,
                    config=link.config or {},
                    required_keys=list(
                        (link.child.config or {}).get("required_keys") or []
                    ),
                )
                for link in links
            ]

            response = CompositeDetailResponse(
                id=str(parent.id),
                name=parent.name,
                description=parent.description or "",
                aggregation_enabled=parent.aggregation_enabled,
                aggregation_function=parent.aggregation_function,
                composite_child_axis=parent.composite_child_axis or "",
                children=[c.model_dump() for c in child_items],
                tags=parent.eval_tags or [],
                created_at=parent.created_at.isoformat() if parent.created_at else "",
                updated_at=parent.updated_at.isoformat() if parent.updated_at else "",
                version_number=new_version.version_number,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "composite_eval_update_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Composite evaluation could not be updated")


def _persist_composite_evaluation(
    *,
    user,
    org,
    workspace,
    parent_template,
    child_links,
    outcome,
    mapping=None,
    model=None,
):
    """Create 1 parent Evaluation + N child Evaluation records.

    Used by the one-shot composite execute endpoint so results persist
    in the same shape as the dataset/experiment runner writes them.
    Returns the parent evaluation ID or None on failure.
    """
    from model_hub.models.evaluation import Evaluation, StatusChoices

    try:
        parent_row = Evaluation.objects.create(
            user=user,
            organization=org,
            workspace=workspace,
            eval_template=parent_template,
            model_name=model,
            status=StatusChoices.COMPLETED,
            input_data={"mapping": mapping} if mapping else {},
            eval_config={
                "composite": True,
                "aggregation_enabled": parent_template.aggregation_enabled,
                "aggregation_function": parent_template.aggregation_function,
            },
            data={
                "aggregate_score": outcome.aggregate_score,
                "aggregate_pass": outcome.aggregate_pass,
                "summary": outcome.summary,
                # The read-only jury report reads this stored run.
                **(
                    {"jury": jury_report}
                    if (jury_report := getattr(outcome, "jury_report", None))
                    is not None
                    else {}
                ),
            },
            reason=outcome.summary or "",
            value=(
                outcome.aggregate_score if parent_template.aggregation_enabled else None
            ),
        )

        child_template_map = {str(link.child_id): link.child for link in child_links}
        for cr in outcome.child_results:
            child_template = child_template_map.get(cr.child_id)
            if not child_template:
                continue
            Evaluation.objects.create(
                user=user,
                organization=org,
                workspace=workspace,
                eval_template=child_template,
                parent_evaluation=parent_row,
                model_name=model,
                status=(
                    StatusChoices.COMPLETED
                    if cr.status in ("completed", "skipped")
                    else StatusChoices.FAILED
                ),
                metadata={"status": "skipped"} if cr.status == "skipped" else None,
                input_data={"mapping": mapping} if mapping else {},
                eval_config={
                    "child_of": str(parent_template.id),
                    "order": cr.order,
                },
                data={
                    "score": cr.score,
                    "output": cr.output,
                    "output_type": cr.output_type,
                    "weight": cr.weight,
                },
                reason=cr.reason or "",
                value=cr.score,
                error_message=cr.error or "",
            )

        return str(parent_row.id)
    except Exception as exc:  # noqa: BLE001 - best-effort persistence boundary; sanitized log
        logger.error(
            "composite_evaluation_persist_failed",
            error_type=type(exc).__name__,
            exception_traceback=sanitized_exception_traceback(exc),
        )
        return None


class CompositeEvalExecuteView(APIView):
    """
    POST /model-hub/eval-templates/<template_id>/composite/execute/

    Execute all child evals in a composite and optionally aggregate results.
    Thin wrapper around `execute_composite_children_sync` — the same helper
    the dataset/experiment `CompositeEvaluationRunner` uses, so aggregation
    semantics stay consistent across surfaces.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompositeEvalExecuteRequestSerializer,
        responses={
            200: CompositeEvalExecuteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import CompositeEvalChild
        from model_hub.types import CompositeExecuteRequest, CompositeExecuteResponse
        from model_hub.utils.composite_execution import (
            execute_composite_children_sync,
            prepare_composite_child,
        )

        try:
            try:
                req = CompositeExecuteRequest(**request.validated_data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            paths = None
            if isinstance(req.config, dict):
                paths = req.config.pop("mapping_paths", None)

            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")

            try:
                parent = _get_accessible_eval_template_for_request(
                    template_id, request, template_type="composite"
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Composite eval template not found.")

            child_links = list(
                CompositeEvalChild.objects.filter(parent=parent, deleted=False)
                .select_related("child", "pinned_version")
                .order_by("order")
            )
            if not child_links:
                return self._gm.bad_request("Composite eval has no children.")

            prepared_children = {
                str(link.child_id): prepare_composite_child(link, org=org)
                for link in child_links
            }

            # Defence in depth — if a child has been edited since it was added
            # to the composite, reject the run with a clear message rather than
            # silently aggregating mismatched score shapes.
            if parent.composite_child_axis:
                for link in child_links:
                    effective_child, _ = prepared_children[str(link.child_id)]
                    try:
                        _validate_child_matches_axis(
                            effective_child, parent.composite_child_axis
                        )
                    except ValueError as ve:
                        return self._gm.bad_request(
                            f"Composite cannot run: {ve} "
                            f"Edit the composite to remove or replace this child."
                        )

            workspace = getattr(request, "workspace", None)

            # A call detail sent as call_context names its call by id: the
            # server's context for that call is used, as in the playground.
            call_context, refusal = composite_call_context(
                request, org, req, child_links
            )
            if refusal:
                return self._gm.bad_request(refusal)
            run_mapping, run_config = composite_run_inputs(req, child_links)

            outcome = execute_composite_children_sync(
                parent=parent,
                child_links=child_links,
                mapping=run_mapping,
                config=run_config,
                org=org,
                workspace=workspace,
                model=req.model,
                input_data_types=req.input_data_types,
                row_context=req.row_context,
                span_context=req.span_context,
                trace_context=req.trace_context,
                session_context=req.session_context,
                call_context=call_context,
                error_localizer=req.error_localizer,
                source="composite_eval",
                prepared_children=prepared_children,
                mapped_keys=_keys_mapped_on_the_page(
                    paths,
                    [link.child for link in child_links],
                    sends_no_paths=bool(req.session_context or call_context),
                ),
            )

            # Persist Evaluation records: 1 parent + N children
            evaluation_id = _persist_composite_evaluation(
                user=request.user,
                org=org,
                workspace=workspace,
                parent_template=parent,
                child_links=child_links,
                outcome=outcome,
                mapping=run_mapping,
                model=req.model,
            )

            completed = sum(
                1 for cr in outcome.child_results if cr.status == "completed"
            )
            failed = sum(1 for cr in outcome.child_results if cr.status == "failed")

            response = CompositeExecuteResponse(
                composite_id=str(parent.id),
                composite_name=parent.name,
                aggregation_enabled=parent.aggregation_enabled,
                aggregation_function=(
                    parent.aggregation_function if parent.aggregation_enabled else None
                ),
                aggregate_score=outcome.aggregate_score,
                aggregate_pass=outcome.aggregate_pass,
                children=[cr.model_dump() for cr in outcome.child_results],
                summary=outcome.summary,
                error_localizer_results=outcome.error_localizer_results,
                total_children=len(outcome.child_results),
                completed_children=completed,
                failed_children=failed,
                evaluation_id=evaluation_id,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:  # noqa: BLE001 - request boundary; fixed 400, sanitized log
            logger.error(
                "composite_eval_execute_failed",
                error_type=type(exc).__name__,
                exception_traceback=sanitized_exception_traceback(exc),
            )
            return self._gm.bad_request("Composite evaluation could not be executed")


class CompositeEvalAdhocExecuteView(APIView):
    """
    POST /model-hub/eval-templates/composite/execute-adhoc/

    Execute a composite eval configuration without persisting it. Used by
    the eval create page so users can test a composite (selected children +
    aggregation settings) before clicking Save. Builds an unsaved parent
    template and unsaved child links in memory and reuses
    `execute_composite_children_sync` so semantics match the persisted path.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompositeEvalAdhocExecuteRequestSerializer,
        responses={
            200: CompositeEvalExecuteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from model_hub.models.evals_metric import CompositeEvalChild
        from model_hub.types import (
            AGGREGATION_FUNCTIONS,
            COMPOSITE_CHILD_AXES,
            CompositeAdhocExecuteRequest,
            CompositeExecuteResponse,
        )
        from model_hub.utils.composite_execution import (
            execute_composite_children_sync,
            prepare_composite_child,
        )

        try:
            try:
                request_data = dict(request.validated_data)
                request_data["child_template_ids"] = [
                    str(child_id) for child_id in request_data["child_template_ids"]
                ]
                req = CompositeAdhocExecuteRequest(**request_data)
            except Exception as e:
                from tfc.utils.errors import format_request_error

                return self._gm.bad_request(format_request_error(e))

            paths = None
            if isinstance(req.config, dict):
                paths = req.config.pop("mapping_paths", None)

            if req.aggregation_function not in AGGREGATION_FUNCTIONS:
                return self._gm.bad_request(
                    f"Invalid aggregation_function. Must be one of: "
                    f"{', '.join(AGGREGATION_FUNCTIONS)}"
                )
            if (
                req.composite_child_axis
                and req.composite_child_axis not in COMPOSITE_CHILD_AXES
            ):
                return self._gm.bad_request(
                    f"Invalid composite_child_axis. Must be one of: "
                    f"{', '.join(COMPOSITE_CHILD_AXES)}"
                )

            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")

            # Same accessibility rule as CompositeEvalCreateView: system evals
            # are visible to everyone, user evals must belong to the caller's org.
            children_qs = EvalTemplate.no_workspace_objects.filter(
                id__in=req.child_template_ids, deleted=False
            ).filter(
                Q(owner=OwnerChoices.SYSTEM.value)
                | Q(owner=OwnerChoices.USER.value, organization=org)
                & _request_workspace_filter(request)
            )
            children_by_id = {str(c.id): c for c in children_qs}
            if len(children_by_id) != len(set(req.child_template_ids)):
                return self._gm.bad_request(
                    "One or more child template IDs are invalid or not accessible."
                )

            # Build an unsaved parent template carrying the aggregation config
            # the runner reads. Never .save() this — it must stay in-memory.
            parent = EvalTemplate(
                name="(adhoc-composite)",
                organization=org,
                owner=OwnerChoices.USER.value,
                template_type="composite",
                aggregation_enabled=req.aggregation_enabled,
                aggregation_function=req.aggregation_function,
                composite_child_axis=req.composite_child_axis,
                pass_threshold=req.pass_threshold,
                config={},
            )

            weights = req.child_weights or {}
            child_configs = req.child_configs or {}
            child_links: list[CompositeEvalChild] = []
            for i, child_id in enumerate(req.child_template_ids):
                child = children_by_id[child_id]
                # Unsaved link object — execute_composite_children_sync only
                # reads .child, .child_id, .order, .weight, .pinned_version, .config.
                link = CompositeEvalChild(
                    parent=parent,
                    child=child,
                    order=i,
                    weight=float(weights.get(child_id, 1.0)),
                    config=child_configs.get(child_id) or {},
                )
                child_links.append(link)

            # As in the saved composite's run: a call detail's id names its
            # call, whose server-built context is used.
            call_context, refusal = composite_call_context(
                request, org, req, child_links
            )
            if refusal:
                return self._gm.bad_request(refusal)
            run_mapping, run_config = composite_run_inputs(req, child_links)

            prepared_children = {}
            for link in child_links:
                child_key = str(link.child_id)
                if child_key not in prepared_children:
                    prepared_children[child_key] = prepare_composite_child(
                        link, org=org
                    )

            if req.composite_child_axis:
                for link in child_links:
                    effective_child, _ = prepared_children[str(link.child_id)]
                    try:
                        _validate_child_matches_axis(
                            effective_child, req.composite_child_axis
                        )
                    except ValueError as ve:
                        return self._gm.bad_request(str(ve))

            outcome = execute_composite_children_sync(
                parent=parent,
                child_links=child_links,
                mapping=run_mapping,
                config=run_config,
                org=org,
                workspace=getattr(request, "workspace", None),
                model=req.model,
                input_data_types=req.input_data_types,
                row_context=req.row_context,
                span_context=req.span_context,
                trace_context=req.trace_context,
                session_context=req.session_context,
                call_context=call_context,
                error_localizer=req.error_localizer,
                source="composite_eval_adhoc",
                prepared_children=prepared_children,
                mapped_keys=_keys_mapped_on_the_page(
                    paths,
                    [link.child for link in child_links],
                    sends_no_paths=bool(req.session_context or call_context),
                ),
            )

            completed = sum(
                1 for cr in outcome.child_results if cr.status == "completed"
            )
            failed = sum(1 for cr in outcome.child_results if cr.status == "failed")

            response = CompositeExecuteResponse(
                composite_id="",
                composite_name=parent.name,
                aggregation_enabled=parent.aggregation_enabled,
                aggregation_function=(
                    parent.aggregation_function if parent.aggregation_enabled else None
                ),
                aggregate_score=outcome.aggregate_score,
                aggregate_pass=outcome.aggregate_pass,
                children=[cr.model_dump() for cr in outcome.child_results],
                summary=outcome.summary,
                error_localizer_results=outcome.error_localizer_results,
                total_children=len(outcome.child_results),
                completed_children=completed,
                failed_children=failed,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:  # noqa: BLE001 - request boundary; fixed 400, sanitized log
            logger.error(
                "composite_eval_adhoc_execute_failed",
                error_type=type(exc).__name__,
                exception_traceback=sanitized_exception_traceback(exc),
            )
            return self._gm.bad_request(
                "Composite evaluation test could not be executed"
            )


class GroundTruthListView(APIView):
    """GET /model-hub/eval-templates/<id>/ground-truth/"""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: GroundTruthListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalGroundTruth
        from model_hub.types import GroundTruthItem, GroundTruthListResponse

        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            try:
                template = _get_accessible_eval_template_for_request(
                    template_id, request
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found.")

            gts = (
                EvalGroundTruth.no_workspace_objects.filter(
                    _request_workspace_filter(request),
                    eval_template=template,
                    deleted=False,
                )
                .filter(Q(organization__isnull=True) | Q(organization=organization))
                .order_by("-created_at")
            )

            items = []
            for gt in gts:
                stale = bool(
                    gt.embedded_row_count > 0
                    and gt.embedding_status
                    in (
                        EvalGroundTruth.EmbeddingStatus.PENDING,
                        EvalGroundTruth.EmbeddingStatus.FAILED,
                    )
                )
                items.append(
                    GroundTruthItem(
                        id=str(gt.id),
                        name=gt.name,
                        description=gt.description or "",
                        file_name=gt.file_name or "",
                        columns=gt.columns or [],
                        row_count=gt.row_count,
                        variable_mapping=gt.variable_mapping,
                        role_mapping=gt.role_mapping,
                        embedding_status=gt.embedding_status,
                        embedded_row_count=gt.embedded_row_count,
                        storage_type=gt.storage_type,
                        created_at=gt.created_at.isoformat() if gt.created_at else "",
                        embeddings_stale=stale,
                        is_active=gt.is_active,
                        enabled=gt.enabled,
                        max_examples=gt.max_examples,
                        similarity_threshold=gt.similarity_threshold,
                    )
                )

            response = GroundTruthListResponse(
                template_id=str(template_id),
                items=[i.model_dump() for i in items],
                total=len(items),
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "ground_truth_list_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Ground truth entries could not be loaded")


class GroundTruthUploadView(APIView):
    """
    POST /model-hub/eval-templates/<id>/ground-truth/upload/

    Supports two modes:
    1. JSON body: { name, columns, data, ... }
    2. Multipart file upload: file (CSV/XLS/XLSX/JSON) + name field
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=GroundTruthUploadRequestSerializer,
        responses={
            200: GroundTruthUploadResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, template_id, *args, **kwargs):
        from model_hub.services.ground_truth_service import GroundTruthService
        from model_hub.types import (
            GroundTruthUploadRequest,
            GroundTruthUploadResponse,
        )

        organization = _request_organization(request)
        if organization is None:
            return self._gm.forbidden_response("Organization context is required.")

        try:
            template = _get_accessible_eval_template_for_request(template_id, request)
        except EvalTemplate.DoesNotExist:
            return self._gm.not_found("Eval template not found.")

        if template.template_type == "composite":
            return self._gm.bad_request(
                "Ground truth cannot be attached to a composite eval. "
                "Attach it to one of its child evals instead."
            )

        request_data = request.validated_data
        uploaded_file = request_data.get("file")

        if uploaded_file:
            from model_hub.utils.ground_truth_parser import (
                MAX_FILE_SIZE_BYTES,
                parse_ground_truth_file,
            )

            if uploaded_file.size > MAX_FILE_SIZE_BYTES:
                return self._gm.bad_request("File exceeds maximum size of 50MB.")
            try:
                columns, data = parse_ground_truth_file(
                    uploaded_file, uploaded_file.name
                )
            except ValueError as exc:
                return self._gm.bad_request(str(exc))
            name = request_data.get("name") or uploaded_file.name.rsplit(".", 1)[0]
            description = request_data.get("description", "")
            file_name = uploaded_file.name
            variable_mapping = request_data.get("variable_mapping")
            role_mapping = request_data.get("role_mapping")
        else:
            from tfc.utils.errors import format_request_error

            try:
                payload = GroundTruthUploadRequest(**request_data)
            except Exception as exc:
                return self._gm.bad_request(format_request_error(exc))
            if not payload.columns:
                return self._gm.bad_request("Columns list is required.")
            name = payload.name
            description = payload.description
            file_name = payload.file_name
            columns = payload.columns
            data = payload.data
            variable_mapping = payload.variable_mapping
            role_mapping = payload.role_mapping

        gt = GroundTruthService.create_from_upload(
            eval_template=template,
            name=name,
            description=description,
            file_name=file_name,
            columns=columns,
            data=data,
            variable_mapping=variable_mapping,
            role_mapping=role_mapping,
            organization=organization,
            workspace=getattr(request, "workspace", None),
        )

        response = GroundTruthUploadResponse(
            id=str(gt.id),
            name=gt.name,
            row_count=gt.row_count,
            columns=gt.columns,
            embedding_status=gt.embedding_status,
        )
        return self._gm.success_response(response.model_dump())


class GroundTruthSetupView(APIView):
    """PUT /model-hub/ground-truth/<id>/setup/"""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=GroundTruthSetupRequestSerializer,
        responses={
            200: GroundTruthSetupResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def put(self, request, ground_truth_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalGroundTruth
        from model_hub.services.ground_truth_service import (
            GroundTruthService,
            ServiceError,
        )
        from model_hub.types import GroundTruthSetupResult

        try:
            gt = _get_accessible_ground_truth(ground_truth_id, request)
        except EvalGroundTruth.DoesNotExist:
            return self._gm.not_found("Ground truth not found.")

        data = request.validated_data
        result = GroundTruthService.update_setup(
            gt=gt,
            eval_template=gt.eval_template,
            variable_mapping=data.get("variable_mapping") or {},
            role_mapping=data.get("role_mapping") or {},
            max_examples=int(data.get("max_examples")),
            enabled=bool(data.get("enabled", True)),
        )
        if isinstance(result, ServiceError):
            return self._gm.bad_request(result.message)
        return self._gm.success_response(GroundTruthSetupResult(**result).model_dump())


class GroundTruthDataView(APIView):
    """GET /model-hub/ground-truth/<id>/data/?page=1&page_size=50"""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: GroundTruthDataResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, ground_truth_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalGroundTruth
        from model_hub.types import GroundTruthDataResponse

        try:
            try:
                gt = _get_accessible_ground_truth(ground_truth_id, request)
            except EvalGroundTruth.DoesNotExist:
                return self._gm.not_found("Ground truth not found.")

            page = max(1, int(request.query_params.get("page", 1)))
            page_size = min(100, max(1, int(request.query_params.get("page_size", 50))))
            total_rows = gt.row_count
            total_pages = math.ceil(total_rows / page_size) if total_rows > 0 else 1

            start = (page - 1) * page_size
            end = start + page_size
            rows = (gt.data or [])[start:end]

            response = GroundTruthDataResponse(
                id=str(gt.id),
                page=page,
                page_size=page_size,
                total_rows=total_rows,
                total_pages=total_pages,
                columns=gt.columns or [],
                rows=rows,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "ground_truth_data_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Ground truth data could not be loaded")


class GroundTruthStatusView(APIView):
    """GET /model-hub/ground-truth/<id>/status/"""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: GroundTruthStatusResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, ground_truth_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalGroundTruth
        from model_hub.types import GroundTruthStatusResponse

        try:
            try:
                gt = _get_accessible_ground_truth(ground_truth_id, request)
            except EvalGroundTruth.DoesNotExist:
                return self._gm.not_found("Ground truth not found.")

            total = gt.row_count or 0
            embedded = gt.embedded_row_count or 0
            progress = (embedded / total * 100) if total > 0 else 0.0
            stale = bool(
                embedded > 0
                and gt.embedding_status
                in (
                    EvalGroundTruth.EmbeddingStatus.PENDING,
                    EvalGroundTruth.EmbeddingStatus.FAILED,
                )
            )

            response = GroundTruthStatusResponse(
                id=str(gt.id),
                embedding_status=gt.embedding_status,
                embedded_row_count=embedded,
                total_rows=total,
                progress_percent=round(progress, 1),
                embeddings_stale=stale,
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "ground_truth_status_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Ground truth status could not be loaded")


class GroundTruthDeleteView(APIView):
    """DELETE /model-hub/ground-truth/<id>/"""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: GroundTruthDeleteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def delete(self, request, ground_truth_id, *args, **kwargs):
        from django.db import transaction

        from model_hub.models.evals_metric import EvalGroundTruth

        try:
            try:
                gt = _get_accessible_ground_truth(ground_truth_id, request)
            except EvalGroundTruth.DoesNotExist:
                return self._gm.not_found("Ground truth not found.")

            with transaction.atomic():
                gt.deleted = True
                gt.deleted_at = timezone.now()
                gt.is_active = False
                gt.save(
                    update_fields=["deleted", "deleted_at", "is_active", "updated_at"]
                )

            return self._gm.success_response({"deleted": True, "id": str(gt.id)})

        except Exception as exc:
            logger.exception(
                "ground_truth_delete_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Ground truth entry could not be deleted")


class GroundTruthTriggerEmbeddingView(APIView):
    """POST /model-hub/ground-truth/<id>/embed/ — trigger embedding generation."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ModelHubEmptyRequestSerializer,
        responses={
            200: GroundTruthEmbedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, ground_truth_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalGroundTruth

        try:
            try:
                gt = _get_accessible_ground_truth(ground_truth_id, request)
            except EvalGroundTruth.DoesNotExist:
                return self._gm.not_found("Ground truth not found.")

            if gt.embedding_status == EvalGroundTruth.EmbeddingStatus.PROCESSING:
                return self._gm.bad_request(
                    "Embedding generation is already in progress."
                )

            if gt.row_count == 0:
                return self._gm.bad_request("No data rows to embed.")

            if not (gt.variable_mapping or {}):
                return self._gm.bad_request(
                    "Variable mapping is empty. Map at least one eval "
                    "variable to a ground truth column before embedding."
                )

            if not serving_available():
                return self._gm.bad_request(SERVING_UNAVAILABLE_MESSAGE)

            # Reset status
            gt.embedding_status = EvalGroundTruth.EmbeddingStatus.PENDING
            gt.embedded_row_count = 0
            gt.save(
                update_fields=["embedding_status", "embedded_row_count", "updated_at"]
            )

            # Trigger async workflow
            import asyncio

            from tfc.temporal.ground_truth.client import trigger_embedding_generation

            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                workflow_run_id = asyncio.run(trigger_embedding_generation(str(gt.id)))
            else:
                running_loop.create_task(trigger_embedding_generation(str(gt.id)))
                workflow_run_id = "scheduled"

            if workflow_run_id is None:
                gt.embedding_status = EvalGroundTruth.EmbeddingStatus.FAILED
                gt.save(update_fields=["embedding_status", "updated_at"])
                return self._gm.bad_request("Failed to trigger embedding generation.")

            return self._gm.success_response(
                {
                    "id": str(gt.id),
                    "embedding_status": EvalGroundTruth.EmbeddingStatus.PENDING,
                    "message": "Embedding generation triggered.",
                }
            )

        except Exception as exc:
            logger.exception(
                "ground_truth_embedding_trigger_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Ground truth embedding could not be started")


def _round_to_usage_bucket(ts, bucket_minutes):
    """Round `ts` down to a chart bucket boundary.

    The rounding MUST match between the per-log key computation and the
    zero-fill loop below — otherwise a log at 14:35 keys to ``14:00`` while
    the zero-fill walks ``00:00 / 06:00 / 12:00 / 18:00`` and the call never
    lands in an emitted bucket (this was a real bug for the 6h/1d periods).
    """
    if bucket_minutes >= 1440:
        return ts.replace(hour=0, minute=0, second=0, microsecond=0)
    if bucket_minutes >= 60:
        hour_size = bucket_minutes // 60
        rounded_hour = (ts.hour // hour_size) * hour_size
        return ts.replace(hour=rounded_hour, minute=0, second=0, microsecond=0)
    rounded_minute = (ts.minute // bucket_minutes) * bucket_minutes
    return ts.replace(minute=rounded_minute, second=0, microsecond=0)


def _finite_usage_metric(value):
    """Return a finite float, or ``None`` for empty CH aggregate sentinels."""

    if value is None:
        return None
    try:
        normalized = float(value)
    except (TypeError, ValueError):
        return None
    return normalized if math.isfinite(normalized) else None


def _eval_usage_pass_threshold(template) -> float | None:
    """The threshold that turns this evaluator's scores into pass or fail.

    None when its runs carry their own verdict: Pass/Fail and choice
    evaluators, and composites (``aggregate_pass``).
    """
    if template.template_type == COMPOSITE:
        return None
    output_type = template.output_type_normalized or _EXPORT_OUTPUT_TYPES.get(
        str((template.config or {}).get("output") or "")
    )
    if output_type != EvalTemplate.OutputTypeNormalized.PERCENTAGE:
        return None
    return resolve_pass_threshold(template)


def _pending_eval_usage_payload(template_id, page, page_size):
    """Return the normal usage shape without publishing false zero totals."""

    return {
        "template_id": str(template_id),
        "is_composite": False,
        "completeness": "pending",
        "unavailable_fields": [],
        "stats": {
            "total_runs": 0,
            "runs_period": 0,
            "success_count": 0,
            "error_count": 0,
            "pass_rate": 0.0,
        },
        "chart": [],
        "table": [],
        "logs": {"total": 0, "page": page, "page_size": page_size},
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
        "query_refreshing": True,
    }


def _empty_eval_usage_payload(template_id, page, page_size):
    """A complete Usage page with no runs and no rows."""

    return {
        "template_id": str(template_id),
        "is_composite": False,
        "completeness": EvalUsageReadCompleteness.COMPLETE.value,
        "unavailable_fields": [],
        "stats": {
            "total_runs": 0,
            "runs_period": 0,
            "success_count": 0,
            "error_count": 0,
            "pass_rate": 0.0,
        },
        "chart": [],
        "table": [],
        "logs": {"total": 0, "page": page, "page_size": page_size},
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "query_completed_at": timezone.now().isoformat(),
        "query_cached": False,
    }


def _refresh_scope_matches(request, cache_identity) -> bool:
    """Whether a refresh computes the project scope it was scheduled for.

    The exact-aggregation worker passes the ``source_scope`` of the identity
    it refreshes. When the projects have changed since the read that
    scheduled it, the refresh publishes nothing; the next read names the new
    scope and schedules its own refresh.
    """
    if not hasattr(request, "_exact_source_scope"):
        return True
    return bool(request._exact_source_scope == cache_identity["source_scope"])


# How a Usage payload lists trace-attached logs. Every payload this code
# computes carries it. During a rolling deploy an older worker can take a
# refresh job keyed by the new identity (it ignores ``trace_logs_by``) and cache
# a payload listed by eval config under it; a payload without the marker is
# therefore a cache miss, as the observe namespaces treat an unmarked latency
# snapshot (graph_metric_statistic.snapshot_names_its_statistic). The value
# names the current rule: a log that recorded its project is listed by that
# project; an older log by the readable projects running this eval now (the
# rule Usage had before sources were recorded). Snapshots computed under an
# earlier value ("source_project", "source_project_unique_in_org") are never
# served.
EVAL_USAGE_TRACE_LOGS_BY = "recorded_source_project"


def eval_usage_snapshot_lists_by_source(snapshot) -> bool:
    """Whether a cached Usage payload was listed by the logs' source."""

    return (
        isinstance(snapshot, dict)
        and snapshot.get("trace_logs_by") == EVAL_USAGE_TRACE_LOGS_BY
    )


# How a Usage payload ends its range: ``end_date`` is exclusive, so a one-day
# pick has no chart bucket and no run at the next midnight. Every payload this
# code computes carries it. An older worker read ``end_date`` as inclusive and
# can still take a refresh job keyed by the new identity during a rolling
# deploy, so a payload without this value is a cache miss.
EVAL_USAGE_RANGE_END = "exclusive"

# ClickHouse timestamps are normalized to UTC-aware datetimes before they are
# serialized. Keep this in the snapshot identity so rows computed before the
# explicit offset was added cannot be served after deployment.
EVAL_USAGE_TIMESTAMP_FORMAT = "utc-offset-v1"


def eval_usage_snapshot_is_servable(snapshot) -> bool:
    """Whether a cached Usage payload was computed under the current rules."""

    return (
        eval_usage_snapshot_lists_by_source(snapshot)
        and snapshot.get("range_end") == EVAL_USAGE_RANGE_END
    )


def _public_eval_usage_payload(payload):
    """A Usage payload as the API returns it: without ``range_end``.

    The marker stays on stored snapshots, where the cache checks it before
    serving one; it is not part of the response contract.
    """

    if isinstance(payload, dict) and "range_end" in payload:
        return {key: value for key, value in payload.items() if key != "range_end"}
    return payload


def _eval_usage_source_project_ids(request, workspace, template_id) -> list[str]:
    """Projects whose trace-attached eval logs the Usage page may list.

    A log that recorded its project is listed by that project, so this is
    every project the caller may read in the workspace, not the projects that
    hold a config of this eval today. Past the bound it falls back to the
    readable projects running this eval now (a disclosed limit).
    """
    workspace_id = str(workspace.id) if workspace else None
    project_ids = readable_source_project_ids(request, workspace_id)
    if project_ids is not None:
        return project_ids
    # Past the bound one ClickHouse read may bind: keep the readable projects
    # that run this eval now, still bounded, rather than drop every trace log.
    logger.warning(
        "eval_usage.source_project_scope_too_large",
        template_id=str(template_id),
        workspace_id=workspace_id,
    )
    configured = CustomEvalConfig.objects.filter(
        eval_template_id=template_id, deleted=False
    ).values("project_id")
    return [
        str(project_id)
        for project_id in readable_source_projects(request, workspace_id)
        .filter(id__in=configured)
        .order_by("id")
        .values_list("id", flat=True)[:MAX_SOURCE_PROJECTS]
    ]


def _eval_usage_configured_project_ids(organization, workspace, template_id):
    """Projects that hold a current config of this eval (older logs only).

    This is the scope Usage listed every trace-attached log by before eval logs
    recorded their project, kept unchanged for the logs that did not; the
    selector limits it to the readable projects.
    """
    project_configs = CustomEvalConfig.objects.filter(
        eval_template_id=template_id,
        deleted=False,
        project__organization=organization,
    )
    if workspace:
        project_configs = project_configs.filter(project__workspace=workspace)
    return [
        str(value)
        for value in project_configs.values_list("project_id", flat=True).distinct()
    ]


def _eval_usage_source_scope(project_ids, configured_project_ids) -> str | None:
    """A short fingerprint of the project scope a Usage snapshot listed by."""
    if project_ids is None:
        return None
    scope = json.dumps([sorted(project_ids), sorted(configured_project_ids or ())])
    return hashlib.sha256(scope.encode()).hexdigest()[:32]


class EvalUsageStatsView(APIView):
    """
    GET /model-hub/eval-templates/<id>/usage/

    Returns usage stats, chart data, and the paginated usage table.
    Query params: page (0-based), page_size, period
    (30m|6h|1d|7d|30d|90d|180d|365d), optional start_date/end_date pair
    (overrides period — sent by the FE for Today / Yesterday / Custom).

    The response is rendered through
    ``EvalUsageStatsResponseResultSerializer(instance=...).data`` at the
    boundary so shape drift surfaces here instead of shipping silently.

    Counts and lists only successful runs from the usage ledger
    (``APICallLog`` rows with status ``success``), from every source: tasks,
    playground, composites, datasets and experiments. Errored and skipped runs
    are not usage but stay in the eval logs (task logs, template eval logs);
    an in-flight run counts once it succeeds. ``error_count`` is therefore 0
    for compatibility. ``pass_rate`` is calculated from the pass/fail verdicts
    in the successful runs in the selected period.
    """

    # A score evaluator returns no verdict of its own: its scores are judged
    # by its current pass threshold.

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    PERIOD_MAP = {
        "30m": timedelta(minutes=30),
        "6h": timedelta(hours=6),
        "1d": timedelta(days=1),
        "7d": timedelta(days=7),
        "30d": timedelta(days=30),
        "90d": timedelta(days=90),
        "180d": timedelta(days=180),
        "365d": timedelta(days=365),
    }

    @validated_request(
        query_serializer=EvalUsageQuerySerializer,
        responses={200: EvalUsageStatsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def get(self, request, template_id, *args, **kwargs):
        previous_exact = None
        try:
            query = request.validated_query_data
            page = query["page"]
            page_size = query["page_size"]
            period = query["period"]

            if APICallLog is None:
                # OSS build — no usage app. Return an empty-but-contracted
                # shape instead of a bare [] so the FE parses it uniformly.
                empty = _empty_eval_usage_payload(template_id, page, page_size)
                return self._gm.success_response(
                    EvalUsageStatsResponseResultSerializer(instance=empty).data
                )

            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None)
            is_worker = getattr(request, "_exact_aggregation_worker", False)
            if (
                workspace is None
                and not is_worker
                and not reads_every_workspace(request)
            ):
                # With no current workspace a caller reads only their own
                # workspaces: an organization Admin or Owner reads every one,
                # anyone else none. Nothing is read or scheduled for them.
                empty = _empty_eval_usage_payload(template_id, page, page_size)
                return self._gm.success_response(
                    EvalUsageStatsResponseResultSerializer(instance=empty).data
                )

            # System templates are global (organization=NULL) and must stay
            # readable — only user-owned templates are org- and
            # workspace-scoped. Without the workspace clause a caller in
            # workspace B could read workspace A's usage just by knowing the
            # template UUID.
            template_qs = EvalTemplate.no_workspace_objects.filter(
                id=template_id, deleted=False
            ).filter(
                Q(owner=OwnerChoices.SYSTEM.value)
                | Q(owner=OwnerChoices.USER.value, organization=organization)
            )
            if workspace:
                template_qs = template_qs.filter(
                    Q(owner=OwnerChoices.SYSTEM.value)
                    | Q(workspace=workspace)
                    | Q(workspace__isnull=True)
                )
            template = template_qs.first()
            if template is None:
                return self._gm.not_found("Eval template not found.")

            # Explicit date range wins over the period string. The query
            # serializer guarantees start/end are both present or both absent.
            if query.get("start_date") and query.get("end_date"):
                start_date = query["start_date"]
                end_date = query["end_date"]
            else:
                period_delta = self.PERIOD_MAP.get(period, timedelta(days=30))
                end_date = timezone.now()
                start_date = end_date - period_delta

            clickhouse_usage_enabled = (
                settings.EVAL_USAGE_CLICKHOUSE_ENABLED and is_clickhouse_enabled()
            )
            source_project_ids = configured_project_ids = None
            if clickhouse_usage_enabled:
                source_project_ids = _eval_usage_source_project_ids(
                    request, workspace, template_id
                )
                configured_project_ids = _eval_usage_configured_project_ids(
                    organization, workspace, template_id
                )
            pass_threshold = _eval_usage_pass_threshold(template)
            cache_identity = {
                "organization_id": str(organization.id),
                "workspace_id": str(workspace.id) if workspace else None,
                "template_id": str(template_id),
                "page": page,
                "page_size": page_size,
                "period": period,
                "start_date": query.get("start_date"),
                "end_date": query.get("end_date"),
                # Snapshots computed before usage became successful runs only
                # still count errors; a new identity never serves them.
                "runs": APICallStatusChoices.SUCCESS.value,
                # Snapshots computed before trace logs were listed by their
                # source (TH-4804) dropped logs whose eval config had moved or
                # been deleted; a new identity never serves them.
                "trace_logs_by": EVAL_USAGE_TRACE_LOGS_BY,
                # Snapshots computed while end_date was inclusive count runs
                # and chart a bucket at the end; a new identity never serves
                # them.
                "range_end": EVAL_USAGE_RANGE_END,
                # The pass and fail counts of a score evaluator depend on its
                # threshold: a snapshot computed under another one, or before
                # scores were judged, is never served.
                "pass_threshold": pass_threshold,
                # Invalidate snapshots serialized without an explicit UTC
                # offset on usage log timestamps.
                "timestamp_format": EVAL_USAGE_TIMESTAMP_FORMAT,
                # Which logs are listed depends on the projects the caller may
                # read and, for older logs, on the projects running this eval:
                # a snapshot computed for another scope is never served.
                "source_scope": _eval_usage_source_scope(
                    source_project_ids, configured_project_ids
                ),
            }
            if is_worker and not _refresh_scope_matches(request, cache_identity):
                return self._gm.custom_error_response(
                    503,
                    "Evaluation usage could not be loaded exactly. Please retry.",
                    code="eval_usage_scope_changed",
                )
            # Snapshots and their refreshes belong to one workspace. A request
            # with no current workspace (an organization Admin or Owner here)
            # reads its rows directly and schedules no refresh.
            uses_snapshots = clickhouse_usage_enabled and workspace is not None
            if uses_snapshots:
                previous_exact = read_exact_snapshot("eval-usage", cache_identity)
                if not eval_usage_snapshot_is_servable(previous_exact):
                    previous_exact = None
                if not is_worker:
                    served_payload = read_or_schedule_exact_snapshot(
                        "eval-usage",
                        cache_identity,
                        # Serve the snapshot, refreshing it in the
                        # background once newer runs exist.
                        refresh=bool(query["refresh"])
                        or eval_usage_snapshot_is_stale(
                            usage_log_model=APICallLog,
                            organization=organization,
                            template_id=template_id,
                            cache_identity=cache_identity,
                            snapshot=previous_exact,
                        ),
                        pending_payload=_pending_eval_usage_payload(
                            template_id,
                            page,
                            page_size,
                        ),
                        accept_snapshot=eval_usage_snapshot_is_servable,
                    )
                    return self._gm.success_response(
                        _public_eval_usage_payload(served_payload)
                    )

            if period in ("30m", "6h", "1d"):
                bucket_minutes = (
                    10 if period == "30m" else (60 if period == "6h" else 360)
                )
            else:
                bucket_minutes = 1440

            usage_read = None
            period_qs = None
            read_completeness = EvalUsageReadCompleteness.COMPLETE.value
            unavailable_fields: list[str] = []
            if clickhouse_usage_enabled:
                usage_read = read_eval_usage(
                    organization_id=str(organization.id),
                    workspace_id=str(workspace.id) if workspace else None,
                    project_ids=source_project_ids or [],
                    configured_project_ids=configured_project_ids or [],
                    template_id=str(template_id),
                    start_date=start_date,
                    end_date=end_date,
                    bucket_minutes=bucket_minutes,
                    page=page,
                    page_size=page_size,
                    pass_threshold=pass_threshold,
                )
                total_runs = usage_read.total_runs
                runs_period = usage_read.runs_period
                read_completeness = usage_read.completeness.value
                unavailable_fields = list(usage_read.unavailable_fields)
            else:
                # Local/OSS fallback. Production has CH enabled and uses the
                # bounded selector above; keeping this path preserves the
                # standalone development contract without a second live-data
                # source in production.
                base_qs = APICallLog.objects.filter(
                    organization=organization,
                    source_id=str(template_id),
                    status=APICallStatusChoices.SUCCESS.value,
                    deleted=False,
                )
                if workspace:
                    base_qs = base_qs.filter(workspace=workspace)
                total_runs = base_qs.count()
                # Half-open like the ClickHouse read: end_date is exclusive.
                period_qs = base_qs.filter(
                    created_at__gte=start_date, created_at__lt=end_date
                )
                runs_period = period_qs.count()

            # Chart data — aggregate by time bucket
            from collections import defaultdict

            chart_data = []
            if usage_read is not None:
                chart_by_bucket = {
                    bucket.bucket.isoformat(): bucket for bucket in usage_read.chart
                }
                current_bucket = _round_to_usage_bucket(start_date, bucket_minutes)
                # An empty half-open range [t, t) has no bucket, even when t
                # falls inside one; the fallback below charts none either.
                while start_date < end_date and current_bucket < end_date:
                    ts_key = current_bucket.isoformat()
                    bucket = chart_by_bucket.get(ts_key)
                    avg_duration = _finite_usage_metric(
                        bucket.avg_duration if bucket else None
                    )
                    avg_score = _finite_usage_metric(
                        bucket.avg_score if bucket else None
                    )
                    chart_data.append(
                        {
                            "timestamp": ts_key,
                            "calls": bucket.calls if bucket else 0,
                            "avg_latency_ms": (
                                round(avg_duration * 1000)
                                if avg_duration is not None and avg_duration < 100
                                else round(avg_duration or 0)
                            ),
                            "avg_score": (
                                round(avg_score, 3) if avg_score is not None else None
                            ),
                            "pass_count": bucket.pass_count if bucket else 0,
                            "fail_count": bucket.fail_count if bucket else 0,
                        }
                    )
                    if bucket_minutes >= 1440:
                        current_bucket += timedelta(days=1)
                    else:
                        current_bucket += timedelta(minutes=bucket_minutes)
            elif runs_period > 0:
                buckets_calls = defaultdict(int)
                buckets_latency = defaultdict(list)
                buckets_scores = defaultdict(list)
                buckets_pass = defaultdict(int)
                buckets_fail = defaultdict(int)

                for log in period_qs.values("created_at", "config", "status"):
                    bucket_key = _round_to_usage_bucket(
                        log["created_at"], bucket_minutes
                    ).isoformat()
                    buckets_calls[bucket_key] += 1

                    # Extract latency + score from config
                    config = log.get("config")
                    if isinstance(config, str):
                        try:
                            config = json.loads(config)
                        except Exception:
                            config = {}
                    if isinstance(config, dict):
                        duration = config.get("duration") or config.get("response_time")
                        if duration:
                            try:
                                buckets_latency[bucket_key].append(float(duration))
                            except (ValueError, TypeError):
                                pass

                        # Extract score/result from output
                        output = config.get("output", {})
                        if isinstance(output, dict):
                            is_composite = config.get("composite") is True
                            score = output.get("output")
                            scored = None
                            if isinstance(score, int | float):
                                scored = score
                                buckets_scores[bucket_key].append(float(score))
                                # Composite logs carry aggregate_pass
                                if is_composite:
                                    agg_pass = output.get("aggregate_pass")
                                    if agg_pass is True:
                                        buckets_pass[bucket_key] += 1
                                    elif agg_pass is False:
                                        buckets_fail[bucket_key] += 1
                            elif isinstance(score, dict):
                                # Choice-format output {label, score} — was
                                # previously skipped, leaving the chart empty
                                # for choice evals even when logs exist.
                                numeric = score.get("score")
                                if isinstance(numeric, int | float):
                                    buckets_scores[bucket_key].append(float(numeric))
                                label = score.get("label", "")
                                if label in ("Passed", "Pass"):
                                    buckets_pass[bucket_key] += 1
                                elif label in ("Failed", "Fail"):
                                    buckets_fail[bucket_key] += 1
                                else:
                                    scored = numeric
                            elif score in ("Passed", "Pass"):
                                buckets_pass[bucket_key] += 1
                                buckets_scores[bucket_key].append(1.0)
                            elif score in ("Failed", "Fail"):
                                buckets_fail[bucket_key] += 1
                                buckets_scores[bucket_key].append(0.0)

                            if (
                                pass_threshold is not None
                                and isinstance(scored, int | float)
                                and not isinstance(scored, bool)
                            ):
                                if determine_pass_fail(scored, pass_threshold):
                                    buckets_pass[bucket_key] += 1
                                else:
                                    buckets_fail[bucket_key] += 1

                # Zero-fill: generate all buckets in the range, rounded with
                # the SAME function as the per-log keys so they line up.
                current_bucket = _round_to_usage_bucket(start_date, bucket_minutes)
                all_bucket_keys = []
                while current_bucket < end_date:
                    all_bucket_keys.append(current_bucket.isoformat())
                    if bucket_minutes >= 1440:
                        current_bucket += timedelta(days=1)
                    else:
                        current_bucket += timedelta(minutes=bucket_minutes)

                for ts_key in all_bucket_keys:
                    latencies = buckets_latency.get(ts_key, [])
                    scores = buckets_scores.get(ts_key, [])
                    avg_latency = sum(latencies) / len(latencies) if latencies else 0
                    avg_score = sum(scores) / len(scores) if scores else None
                    chart_data.append(
                        {
                            "timestamp": ts_key,
                            "calls": buckets_calls.get(ts_key, 0),
                            "avg_latency_ms": (
                                round(avg_latency * 1000)
                                if avg_latency < 100
                                else round(avg_latency)
                            ),
                            "avg_score": (
                                round(avg_score, 3) if avg_score is not None else None
                            ),
                            "pass_count": buckets_pass.get(ts_key, 0),
                            "fail_count": buckets_fail.get(ts_key, 0),
                        }
                    )

            # Paginated logs. The CH path already selected only this page; the
            # local fallback keeps the historical ORM behavior.
            if usage_read is not None:
                total_logs = runs_period
                logs_page = usage_read.logs
            else:
                logs_qs = period_qs.order_by("-created_at")
                total_logs = logs_qs.count()
                logs_page = logs_qs[page * page_size : (page + 1) * page_size]

            # Batch-fetch feedbacks for this page's log IDs
            log_ids = [str(log.log_id) for log in logs_page]
            feedbacks_qs = Feedback.objects.filter(
                source_id__in=log_ids,
                organization=organization,
                deleted=False,
            ).order_by("-created_at")
            feedback_map = {}
            for fb in feedbacks_qs:
                if fb.source_id not in feedback_map:
                    feedback_map[fb.source_id] = {
                        "id": str(fb.id),
                        "value": fb.value,
                        "explanation": fb.explanation or "",
                        "action_type": fb.action_type or "",
                        "created_at": (
                            fb.created_at.isoformat() if fb.created_at else ""
                        ),
                        "user": fb.user.email if fb.user else "",
                    }

            table_rows = []
            _skip_keys = {
                "call_type",
                "image_urls",
                "input_data_types",
                "config",
                "params",
                "model",
                "choices",
                "multi_choice",
                "mapping",
                "mappings",
                "source",
                "reference_id",
                "is_futureagi_eval",
                "required_keys",
                "error_localizer",
                "kb_id",
                "row_context",
                "result",
                "working_copy",
                "version_id",
                "version_number",
            }

            for log in logs_page:
                config = log.config
                if isinstance(config, str):
                    try:
                        config = json.loads(config)
                    except Exception:
                        config = {}

                is_composite_log = (
                    isinstance(config, dict) and config.get("composite") is True
                )

                output_data = (
                    config.get("output", {}) if isinstance(config, dict) else {}
                )
                source = config.get("source", "") if isinstance(config, dict) else ""

                # Extract mapped input variables (the actual eval inputs)
                mappings = (
                    config.get("mappings", {}) if isinstance(config, dict) else {}
                )
                input_vars = {}
                if isinstance(mappings, dict):
                    for k, v in mappings.items():
                        if k not in _skip_keys and v is not None:
                            val_str = str(v) if not isinstance(v, dict | list) else ""
                            if not val_str or val_str.startswith("There seems to be"):
                                continue
                            # Truncate URLs to just show [image] or [url]
                            if val_str.startswith("http"):
                                val_str = (
                                    "[image]"
                                    if any(
                                        ext in val_str.lower()
                                        for ext in (
                                            ".png",
                                            ".jpg",
                                            ".jpeg",
                                            ".webp",
                                            ".gif",
                                            ".svg",
                                        )
                                    )
                                    else "[url]"
                                )
                            else:
                                val_str = val_str[:100]
                            input_vars[k] = val_str

                # Build input summary: "key1: val1, key2: val2"
                if input_vars:
                    input_str = ", ".join(
                        f"{k}: {v[:60]}" for k, v in list(input_vars.items())[:3]
                    )
                else:
                    # Fallback to config.input
                    input_data = (
                        config.get("input", {}) if isinstance(config, dict) else {}
                    )
                    if isinstance(input_data, dict):
                        parts = []
                        for k, v in input_data.items():
                            if v and k not in _skip_keys:
                                parts.append(f"{k}: {str(v)[:60]}")
                        input_str = ", ".join(parts[:3])
                    elif isinstance(input_data, str):
                        input_str = input_data[:200]
                    else:
                        input_str = ""

                # Extract score and reason from output
                score = None
                reason = ""
                result_label = ""
                if isinstance(output_data, dict):
                    raw_output = output_data.get("output")
                    # A stored null reason (older Jev runs) reads as no reason.
                    reason = output_data.get("reason") or ""
                    if isinstance(raw_output, dict):
                        # Choice object: {score, choice} or {score, choices}
                        # (format_eval_value); "label" in an older shape.
                        picked = (
                            raw_output.get("label")
                            or raw_output.get("choice")
                            or raw_output.get("choices")
                            or ""
                        )
                        result_label = (
                            ", ".join(map(str, picked))
                            if isinstance(picked, list)
                            else str(picked)
                        )
                        score = raw_output.get("score")
                    elif isinstance(raw_output, list):
                        # Several choices without scores
                        result_label = ", ".join(map(str, raw_output))
                    elif isinstance(raw_output, int | float):
                        score = raw_output
                    elif isinstance(raw_output, str):
                        result_label = raw_output
                        if raw_output in ("Passed", "Pass"):
                            score = 1.0
                        elif raw_output in ("Failed", "Fail"):
                            score = 0.0

                # Composite-specific: derive result label from aggregate_pass
                if is_composite_log and isinstance(output_data, dict):
                    agg_pass = output_data.get("aggregate_pass")
                    if agg_pass is True:
                        result_label = "Passed"
                    elif agg_pass is False:
                        result_label = "Failed"

                # Surface partial-input warnings stored on output_data.
                # Set by every eval execution path (dataset/playground/
                # tracing) when a custom eval ran with some inputs empty.
                warnings = (
                    output_data.get("warnings")
                    if isinstance(output_data, dict)
                    else None
                )

                # Version column. System templates aren't versioned — show a
                # dash ("" renders as —). User templates: str(version_number)
                # stamped at execution time (null for pre-tracking rows).
                # Stringified deliberately: the contract types this cell as
                # a nullable string, not a string/number union.
                is_working_copy = bool(
                    isinstance(config, dict) and config.get("working_copy")
                )
                if template.owner == OwnerChoices.SYSTEM.value:
                    version_value = ""
                elif is_working_copy:
                    version_value = "Working copy"
                else:
                    version_number = (
                        config.get("version_number")
                        if isinstance(config, dict)
                        else None
                    )
                    version_value = (
                        str(version_number) if version_number is not None else None
                    )

                fallback_input = (
                    config.get("input", {}) if isinstance(config, dict) else {}
                )
                detail_vars = input_vars or (
                    fallback_input if isinstance(fallback_input, dict) else {}
                )

                row = {
                    "row_id": str(log.log_id),
                    "score": {"cell_value": score},
                    "result": {"cell_value": result_label},
                    "input": {"cell_value": input_str[:200]},
                    "reason": {
                        "cell_value": (
                            (reason[:150] + "...") if len(reason) > 150 else reason
                        )
                    },
                    "source": {"cell_value": source},
                    "version": {"cell_value": version_value},
                    "feedback": {"cell_value": feedback_map.get(str(log.log_id))},
                    "created_at": {
                        "cell_value": (
                            log.created_at.isoformat() if log.created_at else ""
                        )
                    },
                    "status": {"cell_value": log.status},
                    "warnings": {"cell_value": warnings or []},
                    "detail": {
                        "input_variables": detail_vars,
                        "output": output_data,
                        "warnings": warnings or [],
                        "mappings": mappings if isinstance(mappings, dict) else {},
                        "model": (
                            config.get("model") if isinstance(config, dict) else None
                        ),
                        "version_id": (
                            config.get("version_id")
                            if isinstance(config, dict)
                            else None
                        ),
                        "version_number": (
                            config.get("version_number")
                            if isinstance(config, dict)
                            else None
                        ),
                        "working_copy": is_working_copy,
                    },
                }

                # Per-variable cell column so the FE can sort/show/hide each
                # input variable individually (dynamic input_var_<name> keys,
                # covered by additionalProperties in the contract).
                for var_key, var_val in detail_vars.items():
                    row[f"input_var_{var_key}"] = {"cell_value": var_val}

                if is_composite_log:
                    children = config.get("children", [])
                    row["composite"] = True
                    row["aggregate_pass"] = (
                        output_data.get("aggregate_pass")
                        if isinstance(output_data, dict)
                        else None
                    )
                    row["detail"]["children"] = children
                    row["detail"]["aggregation_function"] = config.get(
                        "aggregation_function"
                    )
                    row["detail"]["total_children"] = config.get("total_children")
                    row["detail"]["completed_children"] = config.get(
                        "completed_children"
                    )
                    row["detail"]["failed_children"] = config.get("failed_children")

                table_rows.append(row)

            # Usage is successful runs only.  Pass/fail is a verdict metric,
            # however, and must be derived from the successful outputs rather
            # than defaulting to 100 whenever a run exists.  The chart's
            # pass/fail counters judge a score evaluator's numbers by its pass
            # threshold; any other output without a verdict is in neither
            # counter, so it is not in the denominator.
            pass_count = sum(int(point.get("pass_count") or 0) for point in chart_data)
            fail_count = sum(int(point.get("fail_count") or 0) for point in chart_data)
            verdict_count = pass_count + fail_count
            pass_rate = (
                round(pass_count * 100.0 / verdict_count, 2) if verdict_count else 0.0
            )
            stats_response = {
                "total_runs": total_runs,
                "runs_period": runs_period,
                "success_count": runs_period,
                "error_count": 0,
                "pass_rate": pass_rate,
            }
            response = {
                "template_id": str(template_id),
                "is_composite": template.template_type == "composite",
                "completeness": read_completeness,
                "unavailable_fields": unavailable_fields,
                "stats": stats_response,
                "chart": chart_data,
                "table": table_rows,
                "logs": {
                    "total": total_logs,
                    "page": page,
                    "page_size": page_size,
                },
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            }
            if read_completeness != EvalUsageReadCompleteness.COMPLETE.value:
                if previous_exact is not None and not getattr(
                    request, "_exact_aggregation_worker", False
                ):
                    return self._gm.success_response(
                        _public_eval_usage_payload(mark_refresh_failed(previous_exact))
                    )
                return self._gm.custom_error_response(
                    503,
                    "Evaluation usage could not be loaded exactly. Please retry.",
                    code="eval_usage_query_failed",
                )
            # Contract boundary: the serializer builds the wire format. A
            # missing/mistyped field raises here (caught below → 400 + log)
            # instead of shipping a drifted shape to the FE.
            serialized = EvalUsageStatsResponseResultSerializer(instance=response).data
            serialized["trace_logs_by"] = EVAL_USAGE_TRACE_LOGS_BY
            serialized["range_end"] = EVAL_USAGE_RANGE_END
            if getattr(request, "_exact_aggregation_worker", False):
                # The worker returns the payload it publishes, marker included.
                return self._gm.success_response(serialized)
            if uses_snapshots:
                serialized = publish_exact_snapshot(
                    "eval-usage", cache_identity, serialized
                )
            return self._gm.success_response(_public_eval_usage_payload(serialized))

        except EvalUsageReadError as exc:
            logger.warning(
                "eval_usage_stats_bounded_read_failed",
                error_code=exc.code.value,
                operations=exc.operations,
            )
            if getattr(request, "_exact_aggregation_worker", False):
                raise
            if previous_exact is not None:
                return self._gm.success_response(
                    _public_eval_usage_payload(mark_refresh_failed(previous_exact))
                )
            return self._gm.custom_error_response(
                503,
                "Evaluation usage could not be loaded. Please try again later.",
                code=f"eval_usage_{exc.code.value}",
            )
        except Exception:
            logger.exception(
                "eval_usage_stats_failed",
            )
            # Unexpected application defects must retain their original type and
            # traceback.  The global API exception handler owns 500 sanitization;
            # this boundary only maps the selector's typed CH failures to 503.
            raise


class EvalFeedbackListView(APIView):
    """
    GET /model-hub/eval-templates/<id>/feedback-list/

    Paginated feedback list with user info.
    Query params: page (0-based), page_size
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: EvalFeedbackListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import Feedback

        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")

            try:
                if APICallLog is None:
                    return self._gm.success_response([])
                _get_accessible_eval_template(
                    template_id, organization, request=request
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found.")

            page = int(request.GET.get("page", 0))
            page_size = min(int(request.GET.get("page_size", 25)), 100)

            # Get log IDs for this template as strings (Feedback.source_id is CharField)
            log_ids = list(
                APICallLog.objects.filter(
                    source_id=str(template_id),
                    organization=organization,
                    deleted=False,
                ).values_list("log_id", flat=True)[:1000]
            )
            log_id_strs = [str(lid) for lid in log_ids]

            base_qs = (
                Feedback.objects.filter(
                    organization=organization,
                    deleted=False,
                )
                .filter(Q(eval_template_id=template_id) | Q(source_id__in=log_id_strs))
                .select_related("user")
                .order_by("-created_at")
            )

            total = base_qs.count()
            feedbacks = list(base_qs[page * page_size : (page + 1) * page_size])
            edit_contexts = resolve_feedback_edit_contexts(feedbacks)

            items = []
            for fb in feedbacks:
                user_name = ""
                if fb.user:
                    user_name = getattr(fb.user, "name", "") or fb.user.email

                ctx = edit_contexts.get(fb.id) or {
                    "user_eval_metric_id": "",
                    "custom_eval_config_id": "",
                    "experiment_id": "",
                }
                items.append(
                    {
                        "id": str(fb.id),
                        "value": str(fb.value),
                        "explanation": fb.explanation or "",
                        # Trace feedback keeps the person's note here and the
                        # eval's own explanation in `explanation`.
                        "feedback_improvement": fb.feedback_improvement or "",
                        "source": fb.source or "",
                        "source_id": fb.source_id or "",
                        "action_type": fb.action_type or "",
                        "user_name": user_name,
                        # Trace feedback is editable only by its author.
                        "user_id": str(fb.user_id) if fb.user_id else "",
                        "created_at": (
                            fb.created_at.isoformat() if fb.created_at else ""
                        ),
                        "user_eval_metric_id": ctx["user_eval_metric_id"],
                        "custom_eval_config_id": ctx["custom_eval_config_id"],
                        "experiment_id": ctx["experiment_id"],
                    }
                )

            return self._gm.success_response(
                {
                    "template_id": str(template_id),
                    "items": items,
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                }
            )

        except Exception as exc:
            logger.exception(
                "eval_feedback_list_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation feedback could not be loaded")


class VersionCompareView(APIView):
    """
    GET /model-hub/eval-templates/<id>/versions/compare/?a=1&b=2

    Compare two versions of an eval template.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def get(self, request, template_id, *args, **kwargs):
        from model_hub.models.evals_metric import EvalTemplateVersion
        from model_hub.types import VersionCompareResponse, VersionDiff

        try:
            try:
                template = _get_accessible_eval_template_for_request(
                    template_id, request
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found("Eval template not found.")

            version_a = request.query_params.get("a")
            version_b = request.query_params.get("b")

            if not version_a or not version_b:
                return self._gm.bad_request(
                    "Query params 'a' and 'b' (version numbers) are required."
                )

            try:
                va = EvalTemplateVersion.objects.get(
                    eval_template=template, version_number=int(version_a)
                )
                vb = EvalTemplateVersion.objects.get(
                    eval_template=template, version_number=int(version_b)
                )
            except EvalTemplateVersion.DoesNotExist:
                return self._gm.not_found("One or both versions not found.")

            # Compare fields
            diffs = []
            for field in ["criteria", "model"]:
                val_a = getattr(va, field, "") or ""
                val_b = getattr(vb, field, "") or ""
                diffs.append(
                    VersionDiff(
                        field=field,
                        version_a_value=val_a,
                        version_b_value=val_b,
                        changed=val_a != val_b,
                    )
                )

            # Compare config snapshots
            config_a = va.config_snapshot or {}
            config_b = vb.config_snapshot or {}
            diffs.append(
                VersionDiff(
                    field="config_snapshot",
                    version_a_value=str(config_for_reader(config_a, request))[:500],
                    version_b_value=str(config_for_reader(config_b, request))[:500],
                    changed=str(config_a) != str(config_b),
                )
            )

            response = VersionCompareResponse(
                template_id=str(template.id),
                version_a=va.version_number,
                version_b=vb.version_number,
                diffs=[d.model_dump() for d in diffs],
            )
            return self._gm.success_response(response.model_dump())

        except Exception as exc:
            logger.exception(
                "evaluation_version_compare_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation versions could not be compared")


def _playground_trace_and_spans_bounded(
    trace_id, org, project_id=None, *, bounded=False, content=True
):
    """``(trace, spans, read_note)`` for a trace among the caller's projects.

    The caller's projects are ``org``'s projects as ``Project.objects`` lists
    them, which narrows them to the request's workspace. ``Trace`` has no
    workspace field of its own, so the Postgres lookup is pinned to those
    projects as well: a trace id from another workspace of the same
    organization resolves to nothing, and nothing of it is read.

    ``project_id`` (already verified by the caller) pins the read to that
    project, e.g. the project of a span the caller is evaluating; it is used
    only if it is one of the caller's projects.

    ``bounded`` reads the spans through ``list_by_trace_bounded`` (the read
    behind the span input/output digest); ``read_note`` then says when the
    cap was reached. Otherwise every span is read, heavy columns included.

    With ``content=False`` the spans carry metadata only
    (``scalar_metrics_by_trace_ids``, ``bounded`` ignored).
    Returns ``(None, [], None)`` when the trace is not found.
    """
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.eval_loader import trace_from_ch_row
    from tracer.utils.eval import (
        TRACE_CONTEXT_IO_READ_MAX_CHARS,
        TRACE_CONTEXT_SPAN_READ_CAP,
        trace_read_note,
    )

    not_found: tuple[Any, list[Any], Any] = (None, [], None)
    scoped_project_ids = [
        str(p)
        for p in Project.objects.filter(organization=org).values_list("id", flat=True)
    ]
    if project_id:
        if str(project_id) not in scoped_project_ids:
            return not_found
        scoped_project_ids = [str(project_id)]
    if not scoped_project_ids:
        return not_found
    trace = Trace.objects.filter(
        id=trace_id,
        project__organization=org,
        project_id__in=scoped_project_ids,
    ).first()
    read_note = None
    with get_reader() as reader:
        if trace is None:
            # Collector traces need not have a PG row. Resolve duplicate trace IDs
            # only among the caller's projects, then pin both reads to the winner.
            project_id = reader.newest_trace_project(str(trace_id), scoped_project_ids)
            if not project_id:
                return not_found
            row = reader.get_trace_row(str(trace_id), project_id=project_id)
            trace = (
                trace_from_ch_row(row)
                if row
                else Trace(id=trace_id, project_id=project_id)
            )
        if not content:
            spans = reader.scalar_metrics_by_trace_ids(
                [str(trace.id)], project_id=str(trace.project_id)
            )
        elif bounded:
            page = reader.list_by_trace_bounded(
                str(trace.id),
                limit=TRACE_CONTEXT_SPAN_READ_CAP,
                io_max_chars=TRACE_CONTEXT_IO_READ_MAX_CHARS,
                project_id=str(trace.project_id),
            )
            if hasattr(page, "spans") and isinstance(page.spans, (list, tuple)):
                spans = list(page.spans)
                read_note = trace_read_note(len(spans), page.total)
            else:
                spans = reader.list_by_trace(
                    str(trace.id), project_id=str(trace.project_id)
                )
        else:
            spans = reader.list_by_trace(
                str(trace.id), project_id=str(trace.project_id)
            )
    return trace, spans, read_note


def _playground_trace_and_spans(trace_id, org, *, content=True):
    """``(trace, spans)`` for a trace among the caller's projects, in
    (start_time, id) order. With ``content=False`` the spans carry metadata
    only (see ``_playground_trace_and_spans_bounded``)."""
    trace, spans, _read_note = _playground_trace_and_spans_bounded(
        trace_id, org, bounded=False, content=content
    )
    return trace, spans


_ORIG_PLAYGROUND_TRACE_AND_SPANS = _playground_trace_and_spans


def _playground_trace_context(
    trace_id,
    org,
    project_id=None,
) -> dict | None:
    """The playground ``trace_context`` for a trace in the caller's projects
    (``org``'s, narrowed to the request's workspace), else None.

    ``project_id`` pins the read to one already-verified project of ``org``.
    With AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND on (the default) it also
    carries ``span_io``, the clipped span input/output digest, and the spans
    are read capped (``list_by_trace_bounded``); when the cap bites the
    totals cover the spans read and ``span_read_truncated`` says so.
    """
    from tracer.utils.eval import (
        TRACE_CONTEXT_IO_READ_MAX_CHARS,
        build_span_io_digest,
        playground_context_digest_enabled,
    )

    digest = playground_context_digest_enabled()
    if (
        project_id is None
        and _playground_trace_and_spans is not _ORIG_PLAYGROUND_TRACE_AND_SPANS
    ):
        _t, _ch_spans = _playground_trace_and_spans(trace_id, org)
        _read_note = None
    else:
        _t, _ch_spans, _read_note = _playground_trace_and_spans_bounded(
            trace_id, org, project_id=project_id, bounded=digest
        )
    if not _t:
        return None
    # Aggregate the live spans read (all of them unless the capped read
    # reached its cap); the inline list is capped at 200 too.
    _span_count = len(_ch_spans)
    _error_count = sum(1 for s in _ch_spans if s.status == "ERROR")
    _additive = _additive_trace_usage_spans(_ch_spans)
    _total_tokens = sum((s.total_tokens or 0) for s in _additive)
    _total_cost = sum((s.cost or 0.0) for s in _additive)
    _total_latency = sum((s.latency_ms or 0) for s in _ch_spans)
    _start_times = [s.start_time for s in _ch_spans if s.start_time]
    _end_times = [s.end_time for s in _ch_spans if s.end_time]
    _agg_start = min(_start_times) if _start_times else None
    _agg_end = max(_end_times) if _end_times else None

    # Lightweight span summaries for the agent to browse and decide which
    # to drill into. Only fetch essential fields, cap at 200 spans (matches
    # the prior ``.values(...)[:200]`` slice).
    _span_summaries = [
        {
            "id": s.id,
            "name": s.name,
            "observation_type": s.observation_type,
            "status": s.status,
            "status_message": s.status_message,
            "latency_ms": s.latency_ms,
            "model": s.model,
            "total_tokens": s.total_tokens,
            "cost": s.cost,
            "parent_span_id": s.parent_span_id or None,
        }
        for s in _ch_spans[:200]
    ]

    payload = {
        "id": str(_t.id),
        "project_id": (str(_t.project_id) if _t.project_id else None),
        "name": _t.name,
        "session_id": (str(_t.session_id) if _t.session_id else None),
        "metadata": _t.metadata or {},
        "tags": _t.tags or [],
        "input": _t.input,
        "output": _t.output,
        "error": _t.error,
        "created_at": (_t.created_at.isoformat() if _t.created_at else None),
        "span_count": _span_count,
        "error_count": _error_count,
        "total_tokens": _total_tokens,
        "total_cost": (float(round(_total_cost, 6)) if _total_cost else 0),
        "total_latency_ms": _total_latency,
        "start_time": (str(_agg_start) if _agg_start else None),
        "end_time": (str(_agg_end) if _agg_end else None),
        "spans": _span_summaries,
    }
    if digest:
        if _read_note:
            payload["span_read_truncated"] = _read_note
        # Clipped span inputs/outputs (tool spans first), bounded; the span
        # summaries above carry metadata only.
        payload["span_io"] = build_span_io_digest(
            _ch_spans,
            source_clip_chars=TRACE_CONTEXT_IO_READ_MAX_CHARS,
            read_note=_read_note,
        )
    # A trace whose spans, or whose trace row's own metadata, link a simulation
    # call of this organization whose run keeps no recordings is handed over
    # without them, as its spans are. Set only once checked, so a failed check
    # hands over no trace context at all.
    _trace_span_views = [_chspan_to_eval_playground_view(s) for s in _ch_spans]
    _trace_memo: dict = {}
    _trace_evidence = read_trace_context_evidence(
        _t.id,
        _t.project_id,
        org,
        spans=_trace_span_views,
        trace_metadata=payload.get("metadata"),
        memo=_trace_memo,
    )
    return trace_context_for_run(
        payload,
        _trace_span_views,
        org,
        memo=_trace_memo,
        span_evidence=_trace_evidence,
    )


def _playground_session_context(
    session_id,
    org,
    project_id=None,
    *,
    resolved_out: dict[str, Any] | None = None,
) -> dict | None:
    """The playground ``session_context`` for a session in ``org``, else None.

    Resolve the session identity from CH (Slice D, DESIGN §5 /
    PG_ORM_READ_MIGRATION), NOT PG ``TraceSession``: a net-new session (first
    seen post-flip) has no PG row, and a straddler queried by its NEW
    deterministic id would 404 the old ``.first()``. ``resolve_session_fields``
    is remap-aware (straddler old|new id → ONE survivor) and returns
    external_session_id / first_seen / project_id / bookmarked /
    display_name. Absent → None (no error). The org scope is enforced by
    validating the CH-derived project_id belongs to ``org``, so a net-new
    session in another tenant cannot leak.

    ``project_id``, when the caller already verified the row's project,
    narrows the session read to that project; the org check still applies.

    The session's spans are always read capped (see
    ``build_session_context``); with AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND on
    (the default) the context also carries the ``span_io`` digest.
    """
    from tracer.models.project import Project
    from tracer.models.trace_session import TraceSession
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )
    from tracer.utils.eval import (
        build_session_context,
        playground_context_digest_enabled,
    )

    _ss_org_project_ids = [
        str(p)
        for p in Project.objects.filter(organization=org).values_list("id", flat=True)
    ]
    if project_id:
        if str(project_id) not in set(_ss_org_project_ids):
            return None
        _ss_fields = resolve_session_fields(
            [session_id], project_id=str(project_id)
        ).get(str(session_id))
    elif _ss_org_project_ids:
        _ss_fields = resolve_session_fields(
            [session_id], project_ids=_ss_org_project_ids
        ).get(str(session_id))
    else:
        _ss_fields = None
    _ss_project_id = _ss_fields.get("project_id") if _ss_fields else None
    _ss_in_org = bool(_ss_project_id) and str(_ss_project_id) in set(
        _ss_org_project_ids
    )
    if resolved_out is not None:
        resolved_out["loaded"] = True
        resolved_out["fields"] = _ss_fields if _ss_in_org else None
        resolved_out["project_id"] = str(_ss_project_id) if _ss_in_org else None
    if not (_ss_fields and _ss_in_org):
        return None
    # The builder's span read expects the survivor id, not a remapped alias.
    # Resolve only after the project check.
    with get_reader() as reader:
        _canonical_session_id = reader._resolve_session_ids_to_canonical(
            [str(session_id)]
        )[str(session_id)]
    import inspect

    _session_vehicle = TraceSession(
        id=_canonical_session_id,
        project_id=_ss_project_id,
        name=(_ss_fields["display_name"] or _ss_fields["external_session_id"]),
        bookmarked=bool(_ss_fields["bookmarked"]),
        created_at=_ss_fields["first_seen"],
    )
    if "digest" in inspect.signature(build_session_context).parameters:
        _built_session_context = build_session_context(
            _session_vehicle,
            digest=playground_context_digest_enabled(),
            # Test Evaluation always reads the session capped, digest or not.
            capped=True,
        )
    else:
        _built_session_context = build_session_context(_session_vehicle)
    if _built_session_context is not None:
        return session_context_for_run(_built_session_context, org)
    return None


def _playground_requested_contexts(
    template, runtime_config, roots=("trace", "session")
) -> set[str]:
    """Which of the ``roots`` (default ``trace`` / ``session``) it will ask for.

    Mirrors where the evaluator reads its flags: the template's
    ``data_injection``, a runtime ``data_injection`` (top level or under
    ``run_config``), and ``{{trace...}}`` / ``{{session...}}`` references in
    the template prompt (the evaluator turns those flags on itself). A
    union, so a context may be built that a later override disables; that
    costs a read, never a missing context.
    """
    import re

    template_config = getattr(template, "config", None) or {}
    if not isinstance(template_config, dict):
        template_config = {}
    sources = [template_config.get("data_injection")]
    if isinstance(runtime_config, dict):
        sources.append(runtime_config.get("data_injection"))
        run_config = runtime_config.get("run_config")
        if isinstance(run_config, dict):
            sources.append(run_config.get("data_injection"))
    wanted: set[str] = set()
    for flags in sources:
        if not isinstance(flags, dict):
            continue
        for root in roots:
            snake, camel = (
                ("full_row", "fullRow")
                if root == "row"
                else (f"{root}_context", f"{root}Context")
            )
            if flags.get(snake) or flags.get(camel):
                wanted.add(root)
    root_pattern = re.compile(
        rf"\{{\{{\s*({'|'.join(roots)})(?:\.[A-Za-z_]\w*)*\s*\}}\}}"
    )
    for text in (
        template_config.get("rule_prompt"),
        getattr(template, "criteria", None),
    ):
        if isinstance(text, str):
            wanted.update(m.group(1) for m in root_pattern.finditer(text))
    return wanted


def _roots_in_the_text(template, roots) -> set[str]:
    """Which ``{{root}}`` or ``{{root.field}}`` the instructions of a judge name."""
    import re

    config = getattr(template, "config", None)
    if not isinstance(config, dict):
        config = {}
    text = json.dumps(
        [
            config.get("rule_prompt"),
            getattr(template, "criteria", None),
            config.get("messages"),
        ],
        default=str,
    )
    return set(re.findall(rf"\{{\{{\s*({'|'.join(roots)})(?:\.\w+)*\s*\}}\}}", text))


def _clean_ch_id(value) -> str | None:
    text = str(value or "").strip()
    if text in ("", "None", "NULL", "00000000-0000-0000-0000-000000000000"):
        return None
    return text


def _playground_row_trace_and_session(
    span_context, span_id, trace_id, org, *, project_id=None, need_session=True
):
    """``(trace_id, session_id, project_id)`` of the evaluated span or trace.

    All three are None when the row cannot be verified. Read from ClickHouse
    inside the caller's organization's projects. Ids in a client-sent
    ``span_context`` are only lookup keys: the span is read again (pinned to
    its project when that project is the caller's), and only the stored
    row's trace, session and project are returned, so the derived contexts
    describe the same copy of the data as the span under test.

    The session is the span's own ``trace_session_id``; when the span has
    none (and ``need_session``), it falls back to the trace's root span,
    the same lookup production eval tasks use.
    """
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2 import get_reader

    unresolved = (None, None, None)
    lookup_span_id = span_id
    project_hint = None
    if isinstance(span_context, dict):
        lookup_span_id = (
            span_context.get("span_id") or span_context.get("id") or lookup_span_id
        )
        project_hint = span_context.get("project_id") or span_context.get("project")
    if not project_hint and project_id:
        project_hint = project_id
    if not lookup_span_id and not trace_id:
        return unresolved
    org_project_ids = [
        str(p)
        for p in Project.objects.filter(organization=org).values_list("id", flat=True)
    ]
    if not org_project_ids:
        return unresolved
    if project_id and str(project_id) not in org_project_ids:
        return unresolved
    with get_reader() as reader:
        if lookup_span_id:
            scope = (
                [str(project_hint)]
                if project_hint and str(project_hint) in org_project_ids
                else org_project_ids
            )
            span = reader.get(str(lookup_span_id), project_ids=scope)
            if span is not None and str(span.project_id) in org_project_ids:
                span_trace_id = _clean_ch_id(span.trace_id)
                span_session_id = _clean_ch_id(span.trace_session_id)
                if need_session and not span_session_id and span_trace_id:
                    span_session_id = _clean_ch_id(
                        reader.trace_session_ids_by_trace_ids(
                            [span_trace_id], project_ids=[str(span.project_id)]
                        ).get(span_trace_id)
                    )
                return (span_trace_id, span_session_id, str(span.project_id))
        if not trace_id:
            return unresolved
        resolved_project_id = (
            str(project_id)
            if project_id
            else reader.newest_trace_project(str(trace_id), org_project_ids)
        )
        if not resolved_project_id:
            return unresolved
        sessions = reader.trace_session_ids_by_trace_ids(
            [str(trace_id)], project_ids=[str(resolved_project_id)]
        )
    return (
        str(trace_id),
        _clean_ch_id(sessions.get(str(trace_id))),
        str(resolved_project_id),
    )


def _additive_trace_usage_spans(spans: list[Any]) -> list[Any]:
    """Return spans whose usage contributes to trace totals."""
    from tracer.services.clickhouse.query_builders.trace_usage import (
        repeated_usage_summary_ids,
    )

    repeated_ids = repeated_usage_summary_ids([vars(s) for s in spans])
    additive: list[Any] = []
    for span in spans:
        attrs = (
            getattr(span, "span_attributes", None)
            or getattr(span, "attrs_string", None)
            or {}
        )
        if attrs.get("fi.usage.contribution") == "none":
            continue
        if span.observation_type != "llm" and span.id in repeated_ids:
            continue
        additive.append(span)
    return additive


def _chspan_to_eval_playground_view(ch_span):
    """Build a span-shaped namespace that `_build_span_context` can consume.

    `_build_span_context` was written against the Django ``ObservationSpan``
    model and reads ``span.span_attributes`` / ``span.resource_attributes``
    as already-deserialized dicts plus a handful of scalar fields. CHSpan
    stores the same payload across the typed Map columns + ``attributes_extra``
    (merged in ``to_django_dict``) and ``resource_attrs`` (raw JSON string),
    so this shim reassembles the fields under the names the template helper
    expects. Keeping the helper unchanged avoids touching the voice-eval
    enrichment branch on this refactor.
    """
    from types import SimpleNamespace

    from tracer.services.clickhouse.v2.span_reader import CHSpanReader
    from tracer.utils.skill_files_read import nonspan_attributes

    d = CHSpanReader.to_django_dict(ch_span)
    resource_attributes = nonspan_attributes(ch_span.resource_attrs)
    return SimpleNamespace(
        id=d["id"],
        trace_id=d["trace"],
        name=d["name"],
        observation_type=d["observation_type"],
        input=d["input"],
        output=d["output"],
        span_attributes=d["span_attributes"] or {},
        resource_attributes=resource_attributes,
        status=d["status"],
        status_message=d["status_message"],
        model=d["model"],
        provider=d["provider"],
        # Pass the raw datetime objects (not the to_django_dict isoformat
        # string) so `_build_span_context`'s `str(span.start_time)` matches
        # what the Django model emitted before this migration.
        start_time=ch_span.start_time,
        end_time=ch_span.end_time,
        latency_ms=d["latency_ms"],
        cost=d["cost"],
        prompt_tokens=d["prompt_tokens"],
        completion_tokens=d["completion_tokens"],
        total_tokens=d["total_tokens"],
        metadata=d["metadata"] or {},
        tags=d["tags"] or [],
    )


def _keys_mapped_on_the_page(mapping_paths, templates, *, sends_no_paths) -> list[str]:
    """The inputs that were mapped to a field of the chosen row. The page leaves out
    those for which this row has no value: they are empty, and not forgotten. For a
    session or a call it does not say which ones, but it runs only when all are mapped.
    """
    if isinstance(mapping_paths, dict) and mapping_paths:
        return list(mapping_paths)
    if not sends_no_paths:
        return []
    return [
        key
        for template in templates
        for key in (template.config or {}).get("required_keys") or []
    ]


def _execute_playground_eval(
    *,
    runtime_config,
    mapping,
    eval_template,
    org,
    workspace,
    model,
    kb_id,
    error_localizer,
    input_data_types,
    row_context,
    span_context,
    trace_context,
    session_context,
    call_context,
    use_working_copy=False,
    resolved_version=None,
    playground_call_id=None,
    actor_user_id=None,
    mapped_keys=(),
):
    """Run a validated playground evaluation with its resolved contexts."""
    gm = GeneralMethods()
    try:
        # Run the evaluation with the provided config
        response = run_eval_func(
            runtime_config,
            mapping,
            eval_template,
            org,
            model=model,
            error_localizer=error_localizer,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            kb_id=kb_id,
            workspace=workspace,
            input_data_types=input_data_types,
            row_context=row_context,
            span_context=span_context,
            trace_context=trace_context,
            session_context=session_context,
            call_context=call_context,
            use_working_copy=use_working_copy,
            resolved_version=resolved_version,
            # The call found above, by the id it was found by, so a
            # recalculate from this run's log is checked against it.
            playground_call_id=playground_call_id,
            # The signed-in user an agent evaluator's tools run as.
            actor_user_id=actor_user_id,
            mapped_keys=mapped_keys,
        )

        return gm.success_response(
            response if response else "Evaluation has been updated."
        )
    except EvalConfigError as exc:
        # The runner records the failed call and logs this once at WARNING.
        return gm.bad_request(str(exc))
    except UnavailableModelError as exc:
        # The saved model was retired from the catalog: name it so the
        # user can pick another; retrying cannot help. The runner logs
        # this once at WARNING.
        return gm.bad_request(str(exc))
    except CodeEvalSetupError as exc:
        # This install cannot run the code eval (no executor, or no
        # Node.js for JavaScript); the sandbox's message says how to
        # fix that, e.g. by turning on the sandbox profile.
        logger.warning(
            "eval_playground_code_eval_setup_error",
            error_type=type(exc).__name__,
        )
        return gm.bad_request(str(exc))
    except CodeEvalUserScriptError as exc:
        # The runner recorded the failed call and logged this confirmed
        # user script fault once at WARNING; return only the narrow text.
        return gm.bad_request(exc.public_message)
    except MissingProviderKeyError as exc:
        from model_hub.utils.jev_templates import jev_error_response

        # A missing TypeSafe key is the typed JEV_KEY_MISSING, as on the
        # SDK path, so the frontend can key off the code.
        jev_error = jev_error_response(exc)
        if jev_error is not None:
            return jev_error
        # Bring-your-own-key models: say which key to add, from a fixed
        # template rather than the exception text, pointing to AI Gateway
        # > Providers as well as Settings > AI Providers.
        msg = exc.user_message.replace(
            "in settings.",
            "in AI Gateway > Providers or Settings > AI Providers.",
        )
        return gm.bad_request(msg)
    except Exception as exc:  # noqa: BLE001 - playground run boundary; fixed reply, class only
        from agentic_eval.core.llm.provider_keys import ProviderKeyMissingError

        if isinstance(exc, ProviderKeyMissingError):
            return gm.bad_request(
                f"No API key configured for provider '{exc.provider}'. "
                "Add a key in AI Gateway > Providers or Settings > AI Providers."
            )
        if isinstance(exc, EvaluationDenied):
            logger.warning(
                "eval_playground_usage_limit",
                error_type=type(exc).__name__,
            )
            return exc.response(gm)
        from model_hub.utils.jev_templates import jev_error_response

        # A failed Jev run says what to fix: a rejected key will never
        # succeed on retry. The text is fixed per typed code.
        jev_error = jev_error_response(exc)
        if jev_error is not None:
            logger.warning("eval_playground_jev_error", code=jev_error.data["code"])
            return jev_error
        status_code = getattr(exc, "status_code", None)
        reason = failed_evaluation_reason(exc)
        if status_code != 401 and reason != EVALUATION_FAILED_REASON:
            # A retry cannot help: the reason of the provider or of the judge, as a
            # dataset cell shows it. The runner recorded and logged the failed run.
            return gm.bad_request(reason)
        if status_code in (401, 403):
            return gm.bad_request(
                "Provider rejected the API key. Check your key in AI Gateway > Providers or Settings > AI Providers."
            )
        if status_code == 429:
            return gm.bad_request(
                "Provider rate limit or quota exceeded. Check your provider account and retry."
            )
        logger.error(
            "eval_playground_execution_failed",
            error_type=type(exc).__name__,
            exception_traceback=sanitized_exception_traceback(exc),
        )
        return gm.bad_request(EVALUATION_FAILED_REASON)


class EvalPlayGroundAPIView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalPlayGroundSerializer,
        responses={
            200: EvalExecutionResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            402: SDKEvaluationDenialResponseSerializer,
            429: SDKEvaluationDenialResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        if "experiment_preview" in request.validated_data:
            from model_hub.services.experiment_eval_preview import preview_evaluation

            return preview_evaluation(request)
        return self.evaluate(request, request.validated_data)

    def evaluate(self, request, validated_data):
        """Run a saved template on the given inputs. Also for the test of a template by
        its ID (``TestEvaluationTemplateAPIView``)."""
        from tfc.ee_gates import ee_model_gate_for_template

        # The serializer fills in turing_large, which the engine puts ahead of the
        # evaluation's own model. An agent that names no model means the saved one.
        use_saved_model = getattr(request, "mcp_response", False) and not (
            isinstance(request.data, dict) and request.data.get("model")
        )
        if not use_saved_model:
            gate = ee_model_gate_for_template(
                validated_data.get("model"), validated_data.get("template_id")
            )
            if gate is not None:
                return gate

        try:
            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")

            model = validated_data.get("model", None)
            kb_id = validated_data.get("kb_id", None)
            error_localizer = validated_data.get("error_localizer", False)
            runtime_config = validated_data.get("config", {}) or {}
            top_level_params = validated_data.get("params", {}) or {}
            mapping = validated_data.get("mapping", {})
            if not mapping and isinstance(runtime_config, dict):
                mapping = runtime_config.get("mapping", {})
            mapping_paths = validated_data.get("mapping_paths") or {}
            if not mapping_paths and isinstance(runtime_config, dict):
                mapping_paths = runtime_config.get("mapping_paths", {}) or {}
            template_id = validated_data.get("template_id", None)
            use_working_copy = validated_data.get("use_working_copy", False)
            input_data_types = validated_data.get("input_data_types", {})
            if not input_data_types and isinstance(runtime_config, dict):
                input_data_types = runtime_config.get("input_data_types", {})

            # Auto-context payloads. Caller may supply the dicts
            # directly, or IDs that we resolve server-side.
            row_context = validated_data.get("row_context")
            span_context = validated_data.get("span_context")
            trace_context = validated_data.get("trace_context")
            session_context = validated_data.get("session_context")
            call_context = validated_data.get("call_context")
            _span_id = validated_data.get("span_id")
            _trace_id = validated_data.get("trace_id")
            _session_id = validated_data.get("session_id")
            _call_id = validated_data.get("call_id")
            _run_test_id = validated_data.get("run_test_id")
            _project_id = validated_data.get("project_id")
            _pinned_project_id: str | None = None
            if _project_id is not None:
                from tracer.models.project import Project

                if not Project.objects.filter(
                    id=_project_id, organization=org
                ).exists():
                    return self._gm.bad_request("The selected project is unavailable.")
                _pinned_project_id = str(_project_id)
            if span_context is None and _span_id:
                try:
                    # Codex consolidated review P1 (2026-05-26): the legacy ORM
                    # path was unscoped, but the eval playground accepts a
                    # caller-supplied span_id and renders its content into a
                    # template — that's a cross-org read surface. We now
                    # require org-scope verification via a Project lookup on
                    # the span's project_id (CH spans store project_id as a
                    # UUID string).
                    #
                    # CHSpan attribute names differ from the Django model in
                    # two places that _build_span_context reads:
                    # `span_attributes` (typed maps + attributes_extra merge →
                    # use to_django_dict) and `resource_attributes` (CH stores
                    # as JSON string in `resource_attrs`). The shim namespace
                    # below maps both.
                    from tracer.models.project import Project
                    from tracer.services.clickhouse.v2 import get_reader
                    from tracer.services.simulation_recordings import trace_row_metadata

                    # Pinned to the org's projects: the same span id can
                    # exist in another organization.
                    _org_project_ids = [
                        str(p)
                        for p in Project.objects.filter(organization=org).values_list(
                            "id", flat=True
                        )
                    ]
                    with get_reader() as reader:
                        _s = reader.get(str(_span_id), project_ids=_org_project_ids)
                    if (
                        _s
                        and Project.objects.filter(
                            id=_s.project_id, organization=org
                        ).exists()
                    ):
                        # A span is handed over without recordings where it,
                        # any other span of its trace, or the metadata of
                        # its trace's Postgres trace row is linked to a
                        # simulation call of this organization whose run
                        # keeps no recordings, as the trace context is. Its
                        # trace is decided by every physical row of it, with
                        # the evidence read, where the span names a call or
                        # a simulation mark, or the organization has any
                        # simulation call, or else a row of the trace has a
                        # resource mark path (one bounded probe); a trace
                        # the read serves in strict mode hands the span over
                        # with no URL at all, and a probe or read that fails
                        # hands no span context over.
                        _span_context = _build_span_context(
                            _chspan_to_eval_playground_view(_s)
                        )
                        _memo: dict = {}
                        with get_reader() as reader:
                            _trace_spans = read_trace_spans(
                                reader,
                                _s.trace_id,
                                _s.project_id,
                                org,
                                span=_span_context,
                                memo=_memo,
                            )
                        span_context = span_for_run(
                            _span_context,
                            org,
                            _memo,
                            trace_spans=_trace_spans,
                            trace_metadata=trace_row_metadata(
                                _s.trace_id, _s.project_id
                            ),
                        )
                except Exception as _e:  # noqa: BLE001 - no span context then
                    logger.warning(
                        "playground_span_context_unavailable",
                        error_type=type(_e).__name__,
                    )
            if trace_context is None and _trace_id:
                try:
                    trace_context = _playground_trace_context(
                        _trace_id,
                        org,
                        project_id=_pinned_project_id,
                    )
                except Exception as _e:  # noqa: BLE001 - no trace context then
                    logger.warning(
                        "playground_trace_context_unavailable",
                        error_type=type(_e).__name__,
                    )
            _resolved_session_loaded = False
            _resolved_session_fields: dict[str, object] | None = None
            _resolved_session_project_id: str | None = None
            if session_context is None and _session_id:
                _resolved_out: dict[str, Any] = {}
                try:
                    # CH-resolved, org-checked, recording-withholding applied;
                    # see _playground_session_context.
                    session_context = _playground_session_context(
                        _session_id,
                        org,
                        project_id=_pinned_project_id,
                        resolved_out=_resolved_out,
                    )
                except Exception as _e:  # noqa: BLE001 - no session context then
                    session_context = None
                    logger.warning(
                        "playground_session_context_unavailable",
                        error_type=type(_e).__name__,
                    )
                if _resolved_out.get("loaded"):
                    _resolved_session_loaded = True
                    _resolved_session_fields = _resolved_out.get("fields")
                    _resolved_session_project_id = _resolved_out.get("project_id")

            # Resolve session-level dotted-path mapping server-side.
            # The TaskLivePreview session branch sends `mapping_paths`
            # (variable -> dotted path) because its lazy fetch only
            # populates the first trace's spans, so local resolution
            # would silently drop deeper mappings. `_process_session_mapping`
            # walks the real DB models — same code path as the
            # eval-task runtime, so preview results match prod.
            logger.info(
                "eval_playground_session_mapping_inputs",
                extra={
                    "session_id": str(_session_id) if _session_id else None,
                    "mapping_paths_keys": (
                        list(mapping_paths.keys())
                        if isinstance(mapping_paths, dict)
                        else None
                    ),
                    "incoming_mapping_keys": (
                        list(mapping.keys()) if isinstance(mapping, dict) else None
                    ),
                },
            )
            # Checked before the session mapping, which reads the template.
            try:
                eval_template = _get_accessible_eval_template(
                    template_id, org, request=request
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.bad_request(get_error_message("MISSING_EVAL_TEMPLATE"))
            for_agent = getattr(request, "mcp_response", False)
            if (
                not for_agent
                and getattr(eval_template, "template_type", "single") == COMPOSITE
            ):
                # It has no evaluator of its own. "Please retry" would never help.
                return self._gm.bad_request(
                    "This is a composite evaluation, which cannot be run here. Test "
                    "each of its single evaluations instead."
                )
            if for_agent:
                if eval_template.template_type == COMPOSITE:
                    from model_hub.models.evals_metric import CompositeEvalChild

                    names = ", ".join(
                        f"{link.child.name} ({link.child_id})"
                        for link in CompositeEvalChild.objects.filter(
                            parent=eval_template, deleted=False
                        ).select_related("child")
                    )
                    return self._gm.bad_request(
                        "This evaluation combines others and cannot be run here. "
                        f"Run them one at a time: {names or 'it has none'}. "
                        "Nothing was run."
                    )
                # Without its trace the judge still answers, about nothing.
                unread = [
                    name
                    for name, sent, context in (
                        ("span_id", _span_id, span_context),
                        ("trace_id", _trace_id, trace_context),
                        ("session_id", _session_id, session_context),
                    )
                    if sent and not context
                ]
                if unread:
                    return self._gm.bad_request(
                        f"No data could be read for {', '.join(unread)} in this "
                        "workspace. Nothing was run."
                    )

            if (
                isinstance(runtime_config, dict)
                and UNSAVED_DEFINITION_KEY in runtime_config
            ):
                # Test runs the editor's unsaved definition in memory without
                # saving it, and without replacing it with a saved version.
                runtime_config = dict(runtime_config)
                unsaved = runtime_config.pop(UNSAVED_DEFINITION_KEY)
                try:
                    eval_template = unsaved_eval_template(eval_template, unsaved)
                except UnsavedDefinitionError as exc:
                    return self._gm.bad_request(str(exc))
                use_working_copy = True
                if isinstance(unsaved, dict) and unsaved.get("model"):
                    gate = ee_model_gate_for_template(
                        unsaved.get("model"),
                        eval_type=eval_template.eval_type,
                    )
                    if gate is not None:
                        return gate

            if _session_id and isinstance(mapping_paths, dict) and mapping_paths:
                from tracer.models.project import Project
                from tracer.models.trace_session import TraceSession
                from tracer.services.clickhouse.v2.eval_loader import eval_read_source
                from tracer.services.clickhouse.v2.trace_session_dict_reader import (
                    resolve_session_fields,
                )
                from tracer.utils.eval import (
                    EvalInputError,
                    SessionMappingLimitExceeded,
                    _process_session_mapping,
                    session_mapping_limits,
                )

                # Resolve the session identity from CH (Slice D, DESIGN §5 /
                # PG_ORM_READ_MIGRATION) and build an UNSAVED ``TraceSession``
                # vehicle, NOT ``TraceSession.objects.first()`` — the same shape
                # ``evaluate_trace_session_observe`` uses (Slice C). A net-new
                # session has no PG row (old ``.first()`` → None → 400) and a
                # straddler-by-new-id would 404; CH resolves all three states.
                # ``project_id`` is set on the vehicle so the downstream
                # ``_resolve_session_path`` (``traces`` branch) can re-derive the
                # session's trace set from CH spans (the dead ``Trace.session`` FK
                # is None post-flip). Absent → 400, preserving the old contract.
                # Same org check as the session_context branch above: a session
                # whose project is outside ``org`` is treated as absent.
                # Pinned to the org's projects, as the span_id branch is. An
                # empty list would add no filter, so it answers "not found".
                if _resolved_session_loaded:
                    _map_fields = _resolved_session_fields
                    _map_project_id = _resolved_session_project_id
                else:
                    _map_org_project_ids = (
                        [_pinned_project_id]
                        if _pinned_project_id
                        else [
                            str(p)
                            for p in Project.objects.filter(
                                organization=org
                            ).values_list("id", flat=True)
                        ]
                    )
                    if not _map_org_project_ids:
                        return self._gm.bad_request(f"Session {_session_id} not found")
                    _map_fields = resolve_session_fields(
                        [_session_id], project_ids=_map_org_project_ids
                    ).get(str(_session_id))
                    _map_project_id = (
                        cast("str | None", _map_fields.get("project_id"))
                        if _map_fields
                        else None
                    )
                    if not (
                        _map_project_id
                        and str(_map_project_id) in set(_map_org_project_ids)
                    ):
                        _map_fields = None
                        _map_project_id = None
                if _map_fields is None or not _map_project_id:
                    return self._gm.bad_request(f"Session {_session_id} not found")
                _ss_for_mapping = TraceSession(
                    id=_session_id,
                    name=cast(
                        "str | None",
                        _map_fields["display_name"]
                        or _map_fields["external_session_id"],
                    ),
                    bookmarked=bool(_map_fields["bookmarked"]),
                    project_id=_map_project_id,
                )
                try:
                    # Spans linked to a simulation call of this organization
                    # whose run keeps no recordings, or of a trace another span
                    # of which is, are read without them and with no URL at
                    # all: a path to one of their recordings reads as not
                    # found. Each trace is decided by its spans, by every
                    # stored row of it (superseded and deleted versions
                    # included) and by the trace row's own metadata, as the
                    # trace id path above decides its trace context; the
                    # trace row's own fields are served as they are. A failed
                    # evidence read hands nothing over.
                    with (
                        eval_read_source("clickhouse"),
                        span_recordings_withheld(org),
                        session_mapping_limits(),
                    ):
                        resolved_session_mapping = _process_session_mapping(
                            dict(mapping_paths),
                            _ss_for_mapping,
                            template_id,
                        )
                except SessionMappingLimitExceeded as limit_exc:
                    logger.warning(
                        "eval_playground_session_mapping_limit_exceeded",
                        resource=limit_exc.resource,
                        limit=limit_exc.limit,
                        observed=limit_exc.observed,
                    )
                    return self._gm.bad_request(str(limit_exc))
                except ValueError as ve:
                    logger.warning(
                        "eval_playground_session_mapping_failed",
                        error_type=type(ve).__name__,
                    )
                    if isinstance(ve, EvalInputError):
                        # Names only the caller's mapping and session id.
                        return self._gm.bad_request(str(ve))
                    return self._gm.bad_request("Session mapping could not be resolved")
                except TraceSpansUnavailable as _unavailable:
                    logger.warning(
                        "playground_session_mapping_recordings_unavailable",
                        error_type=type(_unavailable).__name__,
                    )
                    return self._gm.bad_request(
                        f"Session {_session_id} could not be read"
                    )
                logger.info(
                    "eval_playground_session_mapping_resolved",
                    extra={
                        "session_id": str(_session_id),
                        "resolved_keys": list(resolved_session_mapping.keys()),
                    },
                )
                # FE-supplied resolved `mapping` wins over the
                # server-side resolution on key collision — lets the
                # caller force a value for a variable if they need to.
                _merged = dict(resolved_session_mapping)
                _merged.update(mapping or {})
                mapping = _merged

            # A named call's context is always built here, from call_id or else
            # from the id of the call_context sent; the caller's own context
            # is not used. A named call that is not found is refused.
            _playground_call = None
            _hosted_ce = None
            _named_call_id = named_call_id(_call_id, call_context)
            if _named_call_id:
                _playground_call = load_playground_call(
                    request, org, _named_call_id, run_test_id=_run_test_id
                )
                if _playground_call is None:
                    return self._gm.bad_request(CALL_UNAVAILABLE_MESSAGE)
                call_context = _playground_call.context
                try:
                    from simulate.services.harness_call_context import is_harness_call

                    if is_harness_call(_playground_call.call_execution):
                        _hosted_ce = _playground_call.call_execution
                except Exception as _e:  # noqa: BLE001 - failure refuses the call
                    logger.warning(
                        "playground_call_unclassified",
                        call_id=str(_named_call_id),
                        error_type=type(_e).__name__,
                    )
                    return self._gm.bad_request(CALL_UNAVAILABLE_MESSAGE)

            if isinstance(runtime_config, dict):
                config_params = runtime_config.get("params", {})
                if (
                    not isinstance(config_params, dict) or not config_params
                ) and isinstance(top_level_params, dict):
                    runtime_config["params"] = top_level_params

            resolved_version = None
            if not use_working_copy:
                from evaluations.engine import instance as eval_instance_module
                from evaluations.engine.version_switch import (
                    build_from_version_enabled,
                )
                from model_hub.services.eval_template_as_of import (
                    template_as_of_version,
                )

                if build_from_version_enabled():
                    resolved_version = eval_instance_module.resolve_version(
                        eval_template, organization=org
                    )
                    eval_template = template_as_of_version(
                        eval_template, resolved_version
                    )

            if use_saved_model:
                from model_hub.services.eval_template_as_of import (
                    normalize_legacy_model_name,
                )

                # Older rows still hold a short name, such as "small".
                model = normalize_legacy_model_name(
                    eval_template.model
                    or (eval_template.config or {}).get("model")
                    or model
                )
                gate = ee_model_gate_for_template(model, template_id)
                if gate is not None:
                    return gate

            from model_hub.utils.jev_templates import validate_jev_binding

            if error := llm_context_error(eval_template.config or {}):
                return self._gm.bad_request(error)
            jev_error = validate_jev_binding(
                eval_template, model=model, runtime_config=runtime_config
            )
            if jev_error is not None:
                return jev_error

            # Flags read before normalization so no runtime key is lost.
            _wanted_contexts = _playground_requested_contexts(
                eval_template, runtime_config
            )

            if for_agent and not mapping:
                # These would reach the model as an empty text, and the run would
                # be billed all the same.
                judge = (eval_template.config or {}).get("eval_type_id")
                if judge == "CustomPromptEvaluator" and _roots_in_the_text(
                    eval_template, ("span", "trace", "session", "call", "row")
                ):
                    return self._gm.bad_request(
                        "An llm evaluation cannot read a whole span, trace or session. "
                        "Create it with eval_type agent, or use {{variables}} and send "
                        "them in mapping. Nothing was run."
                    )
                absent = sorted(_roots_in_the_text(eval_template, ("call", "row")))
                if judge == "AgentEvaluator" and absent:
                    return self._gm.bad_request(
                        f"This evaluation reads a whole {' or '.join(absent)}. "
                        "This tool cannot supply that. Nothing was run."
                    )

            # Validate + coerce function params (matches Dataset / Experiments
            # paths). Without this, FE-sent blank strings flow straight into
            # int()/float() inside eval bodies and crash with cryptic errors.
            try:
                runtime_config = normalize_eval_runtime_config(
                    eval_template.config, runtime_config
                )
            except ValueError as ve:
                return self._gm.bad_request(str(ve))

            from tracer.services.tool_call_loop_input import (
                is_tool_call_loop_eval,
                trace_tool_call_input,
            )

            if is_tool_call_loop_eval(eval_template) and _trace_id:
                from tracer.models.project import Project
                from tracer.models.trace import Trace
                from tracer.services.clickhouse.v2 import get_reader
                from tracer.services.clickhouse.v2.eval_loader import (
                    EvalTelemetryReadError,
                    eval_read_source,
                    get_trace,
                )

                # Observe preview uses the same authoritative store as the
                # trace-task engine, including traces that have no PG row.
                try:
                    with eval_read_source("clickhouse"):
                        active_project_ids = [
                            str(p)
                            for p in Project.objects.filter(
                                organization=org
                            ).values_list("id", flat=True)
                        ]
                        loop_project_id = _pinned_project_id or ""
                        if not loop_project_id and active_project_ids:
                            pg_pid = (
                                Trace.objects.filter(
                                    id=_trace_id,
                                    project_id__in=active_project_ids,
                                )
                                .values_list("project_id", flat=True)
                                .first()
                            )
                            if pg_pid:
                                loop_project_id = str(pg_pid)
                            else:
                                with get_reader() as _loop_reader:
                                    loop_project_id = (
                                        _loop_reader.newest_trace_project(
                                            str(_trace_id), active_project_ids
                                        )
                                        or ""
                                    )
                        if not loop_project_id:
                            deleted_project_ids = [
                                str(p)
                                for p in Project.all_objects.filter(
                                    organization=org, deleted=True
                                ).values_list("id", flat=True)
                            ]
                            if deleted_project_ids:
                                del_pg_pid = (
                                    Trace.objects.filter(
                                        id=_trace_id,
                                        project_id__in=deleted_project_ids,
                                    )
                                    .values_list("project_id", flat=True)
                                    .first()
                                )
                                if del_pg_pid:
                                    loop_project_id = str(del_pg_pid)
                                else:
                                    with get_reader() as _loop_reader:
                                        loop_project_id = (
                                            _loop_reader.newest_trace_project(
                                                str(_trace_id), deleted_project_ids
                                            )
                                            or ""
                                        )
                        loop_trace = get_trace(
                            str(_trace_id), project_id=loop_project_id
                        )
                        if not Project.objects.filter(
                            id=loop_trace.project_id, organization=org
                        ).exists():
                            return self._gm.bad_request(
                                "The selected trace is unavailable."
                            )
                        mapping = trace_tool_call_input(
                            loop_trace, eval_template, runtime_config
                        )
                except ValueError as exc:
                    return self._gm.bad_request(str(exc))
                except (EvalTelemetryReadError, Trace.DoesNotExist):
                    logger.warning("tool_call_loop_preview_telemetry_unavailable")
                    return self._gm.bad_request(
                        "Tool-call telemetry could not be loaded. Please retry."
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("tool_call_loop_preview_failed")
                    return self._gm.bad_request(
                        "Tool-call telemetry could not be loaded. Please retry."
                    )
            elif is_tool_call_loop_eval(eval_template) and "output" not in mapping:
                return self._gm.bad_request(
                    "Select a trace with recorded tool calls to run this evaluation."
                )
            elif for_agent and not (
                _wanted_contexts and (span_context or trace_context or session_context)
            ):
                # A misspelled input would otherwise read as an empty one, and
                # the run would be billed and return a verdict about nothing.
                # Only a judge that was given its trace or session can do without.
                from model_hub.utils.eval_validators import (
                    format_missing_mapping_keys_error,
                    get_required_mapping_keys_for_template,
                )

                sent = mapping if isinstance(mapping, dict) else {}
                missing = [
                    key
                    for key in get_required_mapping_keys_for_template(eval_template)
                    if key not in sent
                ]
                if missing:
                    return self._gm.bad_request(
                        f"{format_missing_mapping_keys_error(missing)}. "
                        "Nothing was run."
                    )
                if _wanted_contexts and not sent:
                    wanted = sorted(_wanted_contexts)
                    return self._gm.bad_request(
                        f"This evaluation reads a whole {' or '.join(wanted)}. Send "
                        f"{' or '.join(f'{name}_id' for name in wanted)}. "
                        "Nothing was run."
                    )
                read = _playground_requested_contexts(
                    eval_template, runtime_config, roots=("span", "call", "row")
                )
                if read and not (sent or span_context or call_context or row_context):
                    return self._gm.bad_request(
                        f"This evaluation reads a whole {' or '.join(sorted(read))}. "
                        + (
                            "Send span_id. "
                            if "span" in read
                            else "This tool cannot supply that. "
                        )
                        + "Nothing was run."
                    )

            if (
                for_agent
                and eval_template.owner == OwnerChoices.SYSTEM.value
                and not has_function_params_schema(eval_template.config)
            ):
                # A built-in check ignores a setting it does not have and
                # answers with the default one, which the caller cannot see.
                # Those with a schema were checked by the normalization above.
                settings = (eval_template.config or {}).get("config")
                sent_settings = (runtime_config or {}).get("params")
                if isinstance(settings, dict) and isinstance(sent_settings, dict):
                    unknown = sorted(set(sent_settings) - set(settings))
                    if settings and unknown:
                        return self._gm.bad_request(
                            f"This evaluation has no setting {', '.join(unknown)}. "
                            f"It has: {', '.join(settings)}. Nothing was run."
                        )

            # Data Injection asks for trace or session context, but the row
            # under test sent only a span (or only a trace). Derive the
            # missing ids from the stored span/trace, inside the caller's
            # organization, so the requested context is actually built
            # instead of silently missing from the evaluator.
            _need_trace = (
                "trace" in _wanted_contexts and trace_context is None and not _trace_id
            )
            _need_session = (
                "session" in _wanted_contexts
                and session_context is None
                and not _session_id
            )
            if _need_trace or _need_session:
                try:
                    _row_trace_id, _row_session_id, _row_project_id = (
                        _playground_row_trace_and_session(
                            span_context,
                            _span_id,
                            _trace_id,
                            org,
                            project_id=_pinned_project_id,
                            need_session=_need_session,
                        )
                    )
                except Exception as _e:  # noqa: BLE001 - read; context skipped
                    logger.warning(
                        "eval_playground_row_context_ids_failed",
                        error_type=type(_e).__name__,
                    )
                    _row_trace_id = _row_session_id = _row_project_id = None
                if _need_trace and _row_trace_id:
                    try:
                        # Pinned to the verified span's project: the same
                        # trace id can exist in several of the org's projects.
                        trace_context = _playground_trace_context(
                            _row_trace_id, org, project_id=_row_project_id
                        )
                    except Exception as _e:  # noqa: BLE001 - read; context skipped
                        logger.warning(
                            "eval_playground_derived_trace_context_failed",
                            error_type=type(_e).__name__,
                        )
                if _need_session and _row_session_id:
                    try:
                        # Narrowed to the verified row's project.
                        session_context = _playground_session_context(
                            _row_session_id, org, project_id=_row_project_id
                        )
                    except Exception as _e:  # noqa: BLE001 - read; context skipped
                        logger.warning(
                            "eval_playground_derived_session_context_failed",
                            error_type=type(_e).__name__,
                        )
                logger.info(
                    "eval_playground_row_context_derived",
                    trace_requested=_need_trace,
                    trace_built=_need_trace and trace_context is not None,
                    session_requested=_need_session,
                    session_built=_need_session and session_context is not None,
                )

            from model_hub.services.knowledge_base_scope import (
                KnowledgeBaseUnavailable,
                validate_scoped_knowledge_bases,
            )

            eval_type_id = (eval_template.config or {}).get("eval_type_id")
            effective_inputs = mapping
            if not effective_inputs and isinstance(runtime_config, dict):
                _skip_keys = {
                    "model",
                    "choices",
                    "multi_choice",
                    "params",
                    "config",
                    "mapping",
                }
                effective_inputs = {}
                for cfg_key, cfg_val in runtime_config.items():
                    if cfg_key not in _skip_keys:
                        effective_inputs[cfg_key] = cfg_val
            try:
                validate_scoped_knowledge_bases(
                    runtime_config,
                    organization_id=org,
                    workspace_id=getattr(request, "workspace", None),
                    kb_id=kb_id,
                    inputs=effective_inputs,
                    input_data_types=input_data_types,
                    detect_uuid_inputs=eval_type_id == "DeterministicEvaluator",
                    require_workspace=True,
                )
            except KnowledgeBaseUnavailable as ve:
                return self._gm.bad_request(str(ve))

            # A hosted harness call with call context on gets the context its evals get at run time; unticked, or any
            # other call, keeps the context above.
            if _hosted_ce is not None:
                from simulate.services.harness_call_context import call_context_for

                call_context = (
                    call_context_for(_hosted_ce, runtime_config, eval_template, model)
                    or call_context
                )

            # Checked on the final values handed to the judge, so the span,
            # trace and session contexts built above from ids are covered too.
            _refusal = playground_recording_refusal(
                _playground_call,
                {
                    "mapping": mapping,
                    "config": runtime_config,
                    "input_data_types": input_data_types,
                    "row_context": row_context,
                    "span_context": span_context,
                    "trace_context": trace_context,
                    "session_context": session_context,
                    "call_context": call_context,
                },
            )
            if _refusal:
                return self._gm.bad_request(_refusal)

            # The final call context, after the hosted harness override above:
            # where the named call's run keeps no recordings, or no call is
            # named and the context is the caller's own, it is handed over
            # with no URL in it.
            call_context = playground_call_context_for_run(
                _playground_call, call_context
            )
            if _playground_call is None:
                # run_eval_func also hands the judge and the usage log a
                # call_context sent in the mapping or config; it names no call.
                mapping = without_call_context_urls(mapping)
                runtime_config = without_call_context_urls(runtime_config)

            return _execute_playground_eval(
                runtime_config=runtime_config,
                mapping=mapping,
                eval_template=eval_template,
                org=org,
                workspace=getattr(request, "workspace", None),
                model=model,
                kb_id=kb_id,
                error_localizer=error_localizer,
                input_data_types=input_data_types,
                row_context=row_context,
                span_context=span_context,
                trace_context=trace_context,
                session_context=session_context,
                call_context=call_context,
                use_working_copy=use_working_copy,
                resolved_version=resolved_version,
                playground_call_id=(
                    _playground_call.context["id"] if _playground_call else None
                ),
                actor_user_id=str(request.user.pk),
                mapped_keys=_keys_mapped_on_the_page(
                    mapping_paths,
                    [eval_template],
                    sends_no_paths=bool(_session_id or _named_call_id),
                ),
            )

        except Exception as exc:  # noqa: BLE001 - request boundary; fixed reply, class only
            logger.error(
                "eval_playground_request_failed",
                error_type=type(exc).__name__,
                exception_traceback=sanitized_exception_traceback(exc),
            )
            return self._gm.bad_request(
                "Evaluation playground request could not be completed"
            )


class EvalCodeSnippetAPIView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: EvalCodeSnippetResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            model = request.query_params.get("model", None)
            mapping = request.query_params.get("mapping", "")
            template_id = request.query_params.get("template_id", None)
            error_localizer = request.query_params.get("error_localizer", False)

            try:
                mapping = json.loads(mapping) if mapping else {}
            except json.JSONDecodeError:
                mapping = {}
            if not template_id:
                return self._gm.bad_request({"error": "template_id is required"})

            try:
                eval_template = _get_accessible_eval_template(
                    template_id, org, request=request
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.bad_request(get_error_message("MISSING_EVAL_TEMPLATE"))

            if not model:
                model = ModelChoices.TURING_LARGE.value

            code = EVAL_PLAYGROUND_PYTHON_CODE.format(
                sdk_base_url_export(),
                SDK_API_KEY_PLACEHOLDER,
                SDK_SECRET_KEY_PLACEHOLDER,
                eval_template.name,
                mapping,
                f'model_name="{model}"',
            )

            data = {
                "template_id": str(template_id),
                "model": model,
                "mapping": mapping,
                "error_localizer": error_localizer,
            }
            curl_code = EVAL_PLAYGROUND_CURL_CODE.format(
                sdk_api_url(),
                SDK_API_KEY_PLACEHOLDER,
                SDK_SECRET_KEY_PLACEHOLDER,
                json.dumps(data),
            )

            js_code = EVAL_PLAYGROUND_JS_CODE.format(
                sdk_api_url(),
                SDK_API_KEY_PLACEHOLDER,
                SDK_SECRET_KEY_PLACEHOLDER,
                json.dumps(data),
            )

            return self._gm.success_response(
                {"python": code, "curl": curl_code, "javascript": js_code}
            )

        except Exception as exc:
            logger.exception(
                "eval_code_snippet_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request(
                "Evaluation code snippet could not be generated"
            )


class EvalPlayGroundFeedbackAPIView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalPlayGroundFeedbackSerializer,
        responses={
            200: EvalPlaygroundFeedbackResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_data
            log_id = validated_data.get("log_id", None)
            action_type = validated_data.get("action_type", None)
            value = validated_data.get("value", None)
            explanation = validated_data.get("explanation", None)

            try:
                if APICallLog is None:
                    return self._gm.success_response([])
                organization = _request_organization(request)
                if organization is None:
                    return self._gm.forbidden_response(
                        "Organization context is required."
                    )
                log = APICallLog.objects.get(
                    log_id=log_id,
                    organization=organization,
                )
                config = parse_api_log_config(log.config)
                required_keys = config.get("required_keys", [])
                input_data_types = config.get("input_data_types", {})
                if not required_keys or len(required_keys) == 0:
                    values = config.get("mappings", {})
                    keys = list(values.keys()) if values else []

                    if len(keys) > 0:
                        required_keys = keys

                values = config.get("mappings", {}).copy()
                if "required_keys" in values:
                    required_keys = values.get("required_keys", [])

                row_dict = config.get("mappings", {})
            except APICallLog.DoesNotExist:
                return self._gm.bad_request("Invalid Evaluation Id provided")

            # The logged inputs become an example for later runs below, and a
            # recalculate runs them again: both are checked first against the
            # simulation call the run was checked against, as a new run is.
            _refusal = logged_run_recording_refusal(
                request,
                organization,
                config,
                {"value": value, "explanation": explanation},
            )
            if _refusal:
                return self._gm.bad_request(_refusal)

            if action_type == "recalculate":
                from model_hub.services.knowledge_base_scope import (
                    KnowledgeBaseUnavailable,
                    validate_scoped_knowledge_bases,
                )

                recalc_org = organization
                # Only a deterministic evaluator reads a bare id in its inputs
                # as a knowledge base. The template says which one runs again:
                # the log's flag also covers another type, and can be missing.
                template_config = None
                if log.source_id:
                    template_config = (
                        EvalTemplate.no_workspace_objects.filter(id=log.source_id)
                        .values_list("config", flat=True)
                        .first()
                    )
                eval_type_id = (template_config or {}).get("eval_type_id")
                detect_uuid = (
                    eval_type_id == "DeterministicEvaluator"
                    if eval_type_id
                    else bool(config.get("is_futureagi_eval", True))
                )
                try:
                    validate_scoped_knowledge_bases(
                        config,
                        organization_id=recalc_org,
                        workspace_id=getattr(request, "workspace", None),
                        kb_id=config.get("kb_id", None),
                        inputs=values,
                        input_data_types=input_data_types,
                        detect_uuid_inputs=detect_uuid,
                        require_workspace=True,
                    )
                except KnowledgeBaseUnavailable as exc:
                    return self._gm.bad_request(str(exc))

            # The feedback belongs to the workspace of its run: that workspace
            # lists it, and later runs there can use it as an example.
            run_workspace = getattr(request, "workspace", None)
            feedback_workspace_id = log.workspace_id or getattr(
                run_workspace, "id", None
            )
            try:
                # No workspace filter: the log is already checked, and feedback
                # saved without a workspace would be missed and saved twice.
                feedback = Feedback.no_workspace_objects.filter(
                    source_id=log_id,
                    source=SourceChoices.EVAL_PLAYGROUND.value,
                    organization=organization,
                ).latest("created_at")
                feedback.value = value
                if explanation:
                    feedback.explanation = explanation
                if action_type:
                    feedback.action_type = action_type
                feedback.workspace_id = feedback.workspace_id or feedback_workspace_id
                feedback.save(
                    update_fields=["value", "explanation", "action_type", "workspace"]
                )
                # print(f"[FEEDBACK] Updated existing feedback id={feedback.id} source_id={log_id} value='{value}' explanation='{explanation}' action_type='{action_type}'", flush=True)

            except Feedback.DoesNotExist:
                # Link feedback to the eval template via the log's source_id
                eval_template = None
                try:
                    eval_template = _get_accessible_eval_template(
                        log.source_id,
                        organization,
                        request=request,
                    )
                except Exception:
                    pass

                feedback = Feedback.objects.create(
                    source=SourceChoices.EVAL_PLAYGROUND.value,
                    source_id=log_id,
                    eval_template=eval_template,
                    user=request.user,
                    value=value,
                    explanation=explanation,
                    action_type=action_type,
                    organization=organization,
                    workspace_id=feedback_workspace_id,
                )
                print(
                    f"[FEEDBACK] Created new feedback id={feedback.id} source_id={log_id} eval_template={eval_template.id if eval_template else None} value='{value}' explanation='{explanation}' action_type='{action_type}'",
                    flush=True,
                )

            row_dict["feedback_comment"] = explanation
            row_dict["feedback_value"] = value
            # Stable identity so a retune/delete tombstones the prior vector
            # for this Feedback record instead of orphaning it.
            row_dict["feedback_id"] = str(feedback.id)

            org_for_embedding = str(organization.id)
            # print(f"[FEEDBACK] Storing embedding for eval_id={log.source_id} org_id={org_for_embedding} required_keys={required_keys} row_dict_keys={list(row_dict.keys())} feedback_value='{value}' feedback_comment='{explanation}'", flush=True)
            embedding_manager = EmbeddingManager()
            try:
                embedding_manager.data_formatter(
                    eval_id=str(log.source_id),
                    row_dict=row_dict,
                    inputs_formater=required_keys,
                    insert=True,
                    organization_id=org_for_embedding,
                    workspace_id=feedback.workspace_id,
                )
            except Exception:
                import traceback

                traceback.print_exc()
            finally:
                embedding_manager.close()

            if action_type == "retune":
                message = "Metric queued for retuning"

            elif action_type == "recalculate":
                message = "Metric queued for recalculation"
                # All args must be JSON-serializable for Temporal.
                # Round-trip through json to strip any Django/Python types
                # (UUID, Decimal, model instances, etc.).
                safe_values = json.loads(json.dumps(values, default=str))
                safe_input_data_types = json.loads(
                    json.dumps(input_data_types, default=str)
                )
                # A run checked against a call (``logged_run_recording_refusal``
                # above) names it in the new log as well: the task reads it
                # from the log named by ``log_id``, so no argument is added
                # that a worker on another release would not accept.
                run_eval_func_task.delay(
                    safe_values,
                    str(log.source_id),
                    str(organization.id),
                    config.get("model", None),
                    config.get("kb_id", None),
                    str(log_id),
                    str(request.workspace.id) if request.workspace else None,
                    input_data_types=safe_input_data_types,
                )
            else:
                pass

            return self._gm.success_response(
                {"message": message, "feedback_id": str(feedback.id)}
            )

        except Exception as exc:
            logger.exception(
                "eval_playground_feedback_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation feedback could not be saved")


class UpdateEvalTemplateView(APIView):
    """Update a single eval template; composite evaluators return 400 and must use PATCH /model-hub/eval-templates/{template_id}/composite/."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=UpdateEvalTemplateSerializer,
        responses={
            200: LegacyEvalTemplateUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")

            validated_data = request.validated_data
            raw_data = request.data

            name = validated_data.get("name", None)
            function_eval = validated_data.get("function_eval", None)
            description = validated_data.get("description", None)
            criteria = validated_data.get("criteria", None)
            eval_tags = validated_data.get("eval_tags", [])
            multi_choice = validated_data.get("multi_choice", False)
            choices_map = validated_data.get("choices_map", {})
            model = validated_data.get("model", None)
            eval_template_id = validated_data.get("eval_template_id", None)
            check_internet = validated_data.get("check_internet", False)
            required_keys = validated_data.get("required_keys", [])
            eval_type_id = validated_data.get("eval_type_id")
            error_localizer_enabled = validated_data.get("error_localizer_enabled")

            request_touches_graded_input = (
                any(
                    key in raw_data
                    for key in (
                        "criteria",
                        "multi_choice",
                        "choices_map",
                        "check_internet",
                        "required_keys",
                        "eval_type_id",
                    )
                )
                or model is not None
                or bool(function_eval)
            )

            with transaction.atomic():
                # Verify workspace-scoped visibility before locking through
                # no_workspace_objects (Postgres rejects SELECT FOR UPDATE on
                # the nullable side of BaseModelManager's workspace LEFT JOIN).
                row = (
                    EvalTemplate.objects.filter(
                        id=eval_template_id,
                        organization=org,
                        owner=OwnerChoices.USER.value,
                        deleted=False,
                    )
                    .values("template_type")
                    .first()
                )
                if row is None:
                    return self._gm.bad_request(
                        get_error_message("MISSING_EVAL_TEMPLATE")
                    )
                if row["template_type"] == COMPOSITE:
                    return self._gm.bad_request(_COMPOSITE_SINGLE_UPDATE_REFUSAL)

                try:
                    eval_template = (
                        EvalTemplate.no_workspace_objects.select_for_update().get(
                            id=eval_template_id,
                            organization=org,
                            owner=OwnerChoices.USER.value,
                            deleted=False,
                        )
                    )
                except EvalTemplate.DoesNotExist:
                    return self._gm.bad_request(
                        get_error_message("MISSING_EVAL_TEMPLATE")
                    )

                _legacy_audited_fields = (
                    "description",
                    "criteria",
                    "eval_tags",
                    "multi_choice",
                    "model",
                    "choices",
                    "config",
                    "error_localizer_enabled",
                    "name",
                )
                _legacy_before = {
                    f: copy.deepcopy(getattr(eval_template, f))
                    for f in _legacy_audited_fields
                }
                _content_before = content_sha256(eval_template)

                config = copy.deepcopy(eval_template.config or {})
                if "description" in raw_data:
                    eval_template.description = description
                if "criteria" in raw_data:
                    eval_template.criteria = criteria
                if "eval_tags" in raw_data:
                    eval_template.eval_tags = eval_tags
                if "multi_choice" in raw_data:
                    eval_template.multi_choice = multi_choice
                    config["multi_choice"] = multi_choice

                if name is not None:
                    if (
                        EvalTemplate.no_workspace_objects.filter(
                            _request_workspace_filter(request),
                            name=name,
                            organization=org,
                            owner=OwnerChoices.USER.value,
                            deleted=False,
                        )
                        .exclude(id=eval_template.id)
                        .exists()
                    ):
                        return self._gm.bad_request(
                            get_error_message("EVAL_TEMPLATE_ALREADY_EXISTS")
                        )
                    else:
                        eval_template.name = name

                if model is not None and (
                    model != eval_template.model or "model" in config
                ):
                    config["model"] = model
                    eval_template.model = model

                if "choices_map" in raw_data:
                    choices_map = choices_map or {}
                    config["choices_map"] = choices_map
                    eval_template.choices = list(choices_map.keys())

                if "check_internet" in raw_data:
                    config["check_internet"] = check_internet

                if "required_keys" in raw_data:
                    config["required_keys"] = required_keys or []

                if function_eval:
                    configuration = config.copy()
                    configuration["function_eval"] = True
                    configuration["config"] = (validated_data.get("config") or {}).get(
                        "config"
                    )
                    config = configuration

                if function_eval or "config" in raw_data:
                    from model_hub.services.knowledge_base_scope import (
                        KnowledgeBaseUnavailable,
                    )
                    from model_hub.utils.eval_knowledge_base import (
                        validate_added_eval_config_knowledge_bases,
                    )

                    try:
                        validate_added_eval_config_knowledge_bases(
                            validated_data.get("config"),
                            eval_template.config,
                            organization=org,
                            workspace=getattr(request, "workspace", None),
                        )
                    except KnowledgeBaseUnavailable as exc:
                        return self._gm.bad_request(str(exc))

                if "eval_type_id" in raw_data:
                    config["eval_type_id"] = eval_type_id

                if error_localizer_enabled is not None:
                    eval_template.error_localizer_enabled = error_localizer_enabled

                eval_template.config = config
                eval_template.updated_at = timezone.now()
                eval_template.save(
                    update_fields=[
                        "description",
                        "criteria",
                        "eval_tags",
                        "multi_choice",
                        "model",
                        "choices",
                        "config",
                        "error_localizer_enabled",
                        "updated_at",
                        "name",
                    ]
                )

                _maybe_save_update_version(
                    eval_template,
                    user=request.user,
                    request_touches_graded_input=request_touches_graded_input,
                )

                _legacy_changed = [
                    f
                    for f in _legacy_audited_fields
                    if getattr(eval_template, f) != _legacy_before[f]
                ]
                if _legacy_changed:
                    audit_eval_template_change(
                        request,
                        eval_template,
                        eval_template_audit.UPDATED,
                        organization=org,
                        route="legacy-update",
                        content_before=_content_before,
                        changed_fields=_legacy_changed,
                    )

            return self._gm.success_response("Evaluation template updated successfully")

        except Exception as exc:
            logger.exception(
                "legacy_eval_template_update_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be updated")


class DeleteEvalTemplateView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DeleteEvalTemplateSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")

            validated_data = request.validated_data
            eval_template_id = validated_data.get("eval_template_id", None)

            try:
                eval_template = (
                    EvalTemplate.no_workspace_objects.filter(
                        id=eval_template_id,
                        organization=org,
                        owner=OwnerChoices.USER.value,
                        deleted=False,
                    )
                    .filter(_request_workspace_filter(request))
                    .get()
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found(get_error_message("MISSING_EVAL_TEMPLATE"))

            if eval_template.workspace_id is None and not (
                _caller_may_delete_org_level_eval_template(request, org)
            ):
                return self._gm.forbidden_response(
                    "Only organization Admins and Owners may delete organization-level evaluation templates"
                )

            # Use transaction to ensure all operations are atomic
            with transaction.atomic():
                eval_template.deleted = True
                eval_template.deleted_at = timezone.now()
                eval_template.save(update_fields=["deleted", "deleted_at"])
                audit_eval_template_change(
                    request,
                    eval_template,
                    eval_template_audit.DELETED,
                    organization=org,
                    route="delete",
                )

                # Delete all related objects that reference this EvalTemplate

                UserEvalMetric.objects.filter(template=eval_template).update(
                    deleted=True, deleted_at=timezone.now()
                )
                PromptEvalConfig.objects.filter(eval_template=eval_template).update(
                    deleted=True, deleted_at=timezone.now()
                )
                CustomEvalConfig.objects.filter(eval_template=eval_template).update(
                    deleted=True, deleted_at=timezone.now()
                )
                InlineEval.objects.filter(
                    evaluation__eval_template=eval_template
                ).update(deleted=True, deleted_at=timezone.now())
                ExternalEvalConfig.objects.filter(eval_template=eval_template).update(
                    deleted=True, deleted_at=timezone.now()
                )
                if APICallLog is not None:
                    APICallLog.objects.filter(source_id=eval_template_id).update(
                        deleted=True, deleted_at=timezone.now()
                    )
                soft_delete_eval_results(
                    EvalLogger.objects.filter(
                        custom_eval_config__eval_template=eval_template
                    )
                )

                # EvalSettings has no FK; cascade on the just-verified template id.
                EvalSettings.objects.filter(
                    eval_id=eval_template.id, deleted=False
                ).update(deleted=True, deleted_at=timezone.now())

            return self._gm.success_response("Evaluation template Deleted successfully")

        except Exception as exc:
            logger.exception(
                "legacy_eval_template_delete_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be deleted")


class DuplicateEvalTemplateView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DuplicateEvalTemplateSerializer,
        responses={
            200: DuplicateEvalTemplateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")

            validated_data = request.validated_data
            eval_template_id = validated_data.get("eval_template_id", None)
            name = validated_data.get("name", None)

            try:
                eval_template = EvalTemplate.objects.get(
                    id=eval_template_id,
                    organization=org,
                    owner=OwnerChoices.USER.value,
                    deleted=False,
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found(get_error_message("MISSING_EVAL_TEMPLATE"))

            if eval_template.eval_type == "remote":
                # A copy has no credentials, so it could not be tested, edited
                # or used to score a run.
                return self._gm.bad_request(
                    "Remote scorers cannot be duplicated. Create a new one."
                )

            if EvalTemplate.objects.filter(
                name=name,
                organization=org,
                owner=OwnerChoices.USER.value,
                deleted=False,
            ).exists():
                return self._gm.bad_request(
                    get_error_message("EVAL_TEMPLATE_ALREADY_EXISTS")
                )

            if eval_template.template_type == COMPOSITE:
                try:
                    new_eval_template = composite_versions.duplicate_composite(
                        eval_template,
                        name=name,
                        organization=org,
                        workspace=(
                            getattr(request, "workspace", None)
                            or get_current_workspace()
                        ),
                        user_child_scope=_request_workspace_filter(request),
                        user=request.user,
                    )
                except EvalTemplate.DoesNotExist:
                    return self._gm.not_found(
                        get_error_message("MISSING_EVAL_TEMPLATE")
                    )
                except composite_versions.CompositeVersionNotRestorable as exc:
                    return self._gm.bad_request(str(exc))
            else:
                fields_to_copy = {
                    field.name: getattr(eval_template, field.name)
                    for field in eval_template._meta.fields
                    if field.name not in ["id", "created_at", "updated_at", "name"]
                }
                fields_to_copy["name"] = name
                fields_to_copy["organization"] = org  # Explicitly set organization
                fields_to_copy["created_at"] = timezone.now()
                fields_to_copy["updated_at"] = timezone.now()

                # Create the new EvalTemplate instance, with its audit row in
                # the same transaction.
                with transaction.atomic():
                    new_eval_template = EvalTemplate.objects.create(**fields_to_copy)
                    audit_eval_template_change(
                        request,
                        new_eval_template,
                        eval_template_audit.CREATED,
                        organization=org,
                        route="duplicate",
                        related_ids={"source_template_id": eval_template.id},
                    )

            return self._gm.success_response(
                {
                    "message": "Evaluation template duplicated successfully",
                    "eval_template_id": str(new_eval_template.id),
                }
            )

        except Exception as exc:
            logger.exception(
                "legacy_eval_template_duplicate_failed",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request("Evaluation template could not be duplicated")


class TestEvaluationTemplateAPIView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _test_saved(self, request, validated_data):
        """Run a saved template as it is, with the model that is saved on it."""
        try:
            template = _get_accessible_eval_template(
                validated_data["template_id"], None, request=request
            )
        except EvalTemplate.DoesNotExist:
            return self._gm.not_found(get_error_message("MISSING_EVAL_TEMPLATE"))
        mapping = validated_data.get("mapping")
        config = validated_data.get("config")
        if not mapping and isinstance(config, dict):
            mapping = config.get("mapping")
        needed = (template.config or {}).get("required_keys") or []
        given = mapping if isinstance(mapping, dict) else {}
        missing = [key for key in needed if key not in given]
        if missing or not given:
            # Before anything is paid for.
            return self._gm.bad_request(
                "mapping must give a text for each input of this template: "
                f"{', '.join(map(str, missing or needed)) or 'its variables'}."
            )
        saved_model = template.model or (template.config or {}).get("model")
        return EvalPlayGroundAPIView().evaluate(
            request,
            {
                "template_id": template.id,
                "mapping": mapping,
                "model": validated_data.get("model") or saved_model or "turing_large",
                "input_data_types": validated_data.get("input_data_types") or {},
                "error_localizer": validated_data.get("error_localizer", False),
            },
        )

    @validated_request(
        request_serializer=TestEvalTemplateSerializer,
        responses={
            200: EvalExecutionResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            402: SDKEvaluationDenialResponseSerializer,
            429: SDKEvaluationDenialResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from tfc.ee_gates import ee_model_gate_for_template

        validated_data = request.validated_data
        if TestEvalTemplateSerializer.names_a_saved_template(validated_data):
            return self._test_saved(request, validated_data)
        validated_data.setdefault("model", "turing_large")
        template_type = validated_data.get("template_type", None)
        gate_eval_type = (
            "code"
            if template_type == EvalTemplateType.FUNCTION.value
            else validated_data.get("eval_type")
        )
        gate = ee_model_gate_for_template(
            validated_data.get("model"),
            template_id=validated_data.get("template_id"),
            eval_type=gate_eval_type,
        )
        if gate is not None:
            return gate

        try:
            raw_config = validated_data.get("config")
            if not isinstance(raw_config, dict):
                return self._gm.bad_request("config must be a JSON object.")
            mappings = raw_config.get("mapping", {})
            if not isinstance(mappings, dict):
                mappings = {}
            if getattr(request, "mcp_response", False):
                # As in the playground: a misspelled input would be billed and
                # return a verdict about nothing.
                from model_hub.utils.eval_validators import (
                    format_missing_mapping_keys_error,
                )

                missing = [
                    key
                    for key in validated_data.get("required_keys") or []
                    if key not in mappings
                ]
                if missing:
                    return self._gm.bad_request(
                        f"{format_missing_mapping_keys_error(missing)}. The inputs go "
                        "in config.mapping. Nothing was run."
                    )
            input_data_types = validated_data.get("input_data_types", {})
            model = validated_data.get("model", None)
            config = raw_config
            org = _request_organization(request)
            if org is None:
                return self._gm.bad_request("Organization is required.")
            workspace = getattr(request, "workspace", None)
            eval_template = None

            if not template_type:
                return self._gm.bad_request(get_error_message("MISSING_TEMPLATE_TYPE"))

            try:
                config = prepare_user_eval_config(
                    validated_data, True, organization=org, workspace=workspace
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found(get_error_message("MISSING_EVAL_TEMPLATE"))
            except UnavailableModelError as exc:
                # An LLM judge's provider is resolved here, before the runner
                # (which logs the catalog misses it raises itself).
                logger.warning(
                    "evaluation_configuration_invalid",
                    error_type=type(exc).__name__,
                    model=exc.model_name,
                )
                return self._gm.bad_request(str(exc))
            template_eval_type = "llm"
            if template_type == EvalTemplateType.FUTUREAGI.value:
                eval_id = "DeterministicEvaluator"

            elif template_type == EvalTemplateType.LLM.value:
                eval_id = "CustomPromptEvaluator"
                data_config = config.get("config", {})
                data_config["organization_id"] = str(org.id)
                config["config"] = data_config

            elif template_type == EvalTemplateType.FUNCTION.value:
                template_eval_type = "code"
                eval_id = validated_data.get("eval_type_id")
                if not eval_id:
                    return self._gm.bad_request(
                        "eval_type_id is required for Function evaluations"
                    )

                template_id = validated_data.get("template_id")
                if template_id:
                    function_template = _get_accessible_eval_template(
                        template_id, org, request=request
                    )
                    template_config = function_template.config or {}
                    template_config_eval_id = template_config.get("eval_type_id")
                    if template_config_eval_id and str(template_config_eval_id) != str(
                        eval_id
                    ):
                        return self._gm.bad_request(
                            "template_id eval_type_id does not match request eval_type_id"
                        )

                    if (
                        workspace is not None
                        and function_template.owner == OwnerChoices.USER.value
                        and function_template.workspace_id is not None
                        and str(function_template.workspace_id) != str(workspace.id)
                    ):
                        return self._gm.bad_request(
                            "Evaluation template is not accessible in this workspace"
                        )
                elif eval_id == "CustomCodeEval":
                    # Every code evaluation has this engine, so the engine alone
                    # names none of them: only the code in the request can run.
                    function_template = None
                    function_config = dict(config.get("config") or {})
                    nested_config = dict(function_config.get("config") or {})
                    code = nested_config.get("code") or raw_config.get("code")
                    if not isinstance(code, str) or not code.strip():
                        return self._gm.bad_request(
                            "Send the code to test in config.config.code, or "
                            "template_id to run a saved evaluation."
                        )
                    nested_config["code"] = code
                    config["config"] = {**function_config, "config": nested_config}
                else:
                    # A built-in function, for its parameter rules. An evaluation
                    # somebody saved is run only by its template_id. "system" is
                    # also the default owner, so the scope is named as well.
                    function_template = (
                        EvalTemplate.no_workspace_objects.filter(
                            owner=OwnerChoices.SYSTEM.value,
                            organization__isnull=True,
                            workspace__isnull=True,
                            config__eval_type_id=eval_id,
                            deleted=False,
                        )
                        .order_by("-updated_at")
                        .first()
                    )
                eval_template = function_template

                if function_template and has_function_params_schema(
                    function_template.config
                ):
                    prepared_params = (config.get("configuration") or {}).get("params")
                    if prepared_params is not None:
                        config["params"] = prepared_params
                    config = normalize_eval_runtime_config(
                        function_template.config, config
                    )
                else:
                    outer_config = config.get("config", {})
                    func_config = outer_config.get("config", {})

                    for key, value in func_config.items():
                        if (
                            isinstance(value, list)
                            and value
                            and isinstance(value[0], dict)
                            and "value" in value[0]
                        ):
                            func_config[key] = [item.get("value") for item in value]

                    config["config"] = func_config
                # Function evals use Pass/Fail output type
                config["output"] = EvalOutputType.PASS_FAIL.value

            else:
                return self._gm.bad_request(
                    f"Unsupported template_type: {template_type}"
                )

            # This route names no call. A call_context sent in the mapping, the
            # config or the logged top-level mapping reaches the judge or the
            # usage log through run_eval_func, so each is served with no URL.
            mappings = without_call_context_urls(mappings)
            config = without_call_context_urls(config)
            config["config"] = without_call_context_urls(config.get("config"))
            # A Function template with no params schema keeps the sent config
            # under "configuration" too, which is logged and, with an empty
            # mapping, handed to the judge.
            configuration = config.get("configuration")
            if isinstance(configuration, dict):
                sent_config = configuration.get("config")
                if isinstance(sent_config, dict):
                    config["configuration"] = {
                        **configuration,
                        "config": without_call_context_urls(sent_config),
                    }

            if eval_template is None:
                template_config = dict(config.get("config", {}) or {})
                template_config.setdefault("eval_type_id", eval_id)
                template_config.setdefault("output", config.get("output"))
                eval_template = EvalTemplate(
                    id=uuid.uuid4(),
                    name=validated_data.get("name") or "eval_playground_test",
                    description=validated_data.get("description") or "",
                    organization=org,
                    workspace=workspace,
                    owner=OwnerChoices.USER.value,
                    eval_type=template_eval_type,
                    config=template_config,
                    criteria=validated_data.get("criteria") or "",
                    choices=config.get("choices") or [],
                    multi_choice=validated_data.get("multi_choice", False),
                    model=model,
                )

            from model_hub.utils.jev_templates import validate_jev_binding

            jev_error = validate_jev_binding(
                eval_template, model=model, runtime_config=config
            )
            if jev_error is not None:
                return jev_error

            from model_hub.services.knowledge_base_scope import (
                KnowledgeBaseUnavailable,
                validate_scoped_knowledge_bases,
            )

            try:
                validate_scoped_knowledge_bases(
                    config,
                    organization_id=org,
                    workspace_id=workspace,
                    kb_id=validated_data.get("kb_id"),
                    inputs=mappings,
                    input_data_types=input_data_types,
                    detect_uuid_inputs=eval_id == "DeterministicEvaluator",
                    require_workspace=True,
                )
            except KnowledgeBaseUnavailable as exc:
                return self._gm.bad_request(str(exc))

            # Run the evaluation with the provided config
            response = run_eval_func(
                config,
                mappings,
                eval_template,
                org,
                input_data_types=input_data_types,
                type="user_built",
                model=model,
                eval_id=eval_id,
                error_localizer=validated_data.get("error_localizer", False),
                test=True,
                source="eval_playground_test",
                workspace=workspace,
                actor_user_id=str(request.user.pk),
            )

            return self._gm.success_response(response)

        except EvalConfigError as exc:
            return self._gm.bad_request(str(exc))
        except UnavailableModelError as exc:
            # As in the eval playground: name the retired model. The runner
            # already logged it at WARNING.
            return self._gm.bad_request(str(exc))
        except CodeEvalSetupError as exc:
            # As in the eval playground: the sandbox's setup hint is safe to show.
            logger.warning(
                "evaluation_template_test_code_eval_setup_error",
                error_type=type(exc).__name__,
            )
            return self._gm.bad_request(str(exc))
        except CodeEvalUserScriptError as exc:
            # The runner recorded the failed call and logged this confirmed
            # user script fault once at WARNING; return only the narrow text.
            return self._gm.bad_request(exc.public_message)
        except MissingProviderKeyError as exc:
            from model_hub.utils.jev_templates import jev_error_response

            # As in the eval playground: a missing TypeSafe key is typed, any
            # other says which key to add.
            jev_error = jev_error_response(exc)
            if jev_error is not None:
                return jev_error
            return self._gm.bad_request(exc.user_message)
        except EvaluationDenied as denial:
            logger.warning("evaluation_template_test_denied", code=denial.code)
            return denial.response(self._gm)
        except Exception as exc:  # noqa: BLE001 - template test boundary; fixed reply, class only
            from model_hub.utils.jev_templates import jev_error_response

            jev_error = jev_error_response(exc)
            if jev_error is not None:
                logger.warning(
                    "evaluation_template_test_jev_error", code=jev_error.data["code"]
                )
                return jev_error
            logger.error(
                "evaluation_template_test_failed",
                error_type=type(exc).__name__,
                exception_traceback=sanitized_exception_traceback(exc),
            )
            return self._gm.bad_request(
                "Evaluation template test could not be completed"
            )


def get_display_value(value):
    """
    Convert a given value to a displayable string format for cell rendering.
    """
    if isinstance(value, str):
        return value
    elif isinstance(value, list):
        result = ""
        for item in value:
            if item and not isinstance(item, str):
                item = str(item)
            result += item + "\n"
        return result
    elif isinstance(value, dict):
        return json.dumps(value)
    return ""


def get_column_data(eval_template_id, source, user):
    try:
        with transaction.atomic():
            try:
                setting, created = EvalSettings.objects.get_or_create(
                    eval_id=eval_template_id, source=source, deleted=False, user=user
                )
            except IntegrityError:
                setting = EvalSettings.objects.get(
                    eval_id=eval_template_id, source=source, deleted=False, user=user
                )

            column_data = setting.column_config if setting else []

            if not column_data or len(column_data) == 0:
                column_data = create_column_config_playground(eval_template_id, source)

            setting.column_config = column_data
            setting.save(update_fields=["column_config"])

            return column_data

    except Exception as e:
        logger.exception(f"Error in get_column_data: {str(e)}")
        return []


def populate_log_row_data(
    eval_template,
    logs,
    key_map,
    *,
    feedback_by_log_id: dict[str, tuple[Any, Any]] | None = None,
    deadline: ReadDeadline | None = None,
):
    try:
        row_data = []
        for row_index, log in enumerate(logs):
            if (
                deadline is not None
                and row_index % EVAL_LOG_ROW_DEADLINE_CHECK_INTERVAL == 0
            ):
                deadline.remaining_ms(floor_ms=1)
            config = parse_api_log_config(log.config)
            if not isinstance(config, dict):
                config = {}
            column_config = {
                # A page refresh must address the same grid row. Random UUIDs made
                # selection and retry reconciliation nondeterministic.
                "row_id": str(log.log_id),
            }

            input_data = config.get("mappings", {})
            if not isinstance(input_data, dict):
                input_data = {}
            output = config.get("output", None)

            def feedback_values(current_log=log):
                if feedback_by_log_id is not None:
                    return feedback_by_log_id.get(
                        str(current_log.log_id),
                        ("", ""),
                    )
                if not current_log.log_id:
                    return "", ""
                try:
                    feedback = Feedback.objects.get(
                        source_id=current_log.log_id,
                        source=SourceChoices.EVAL_PLAYGROUND.value,
                        organization=current_log.organization,
                    )
                except Feedback.DoesNotExist:
                    return "", ""
                return feedback.value, feedback.explanation

            for column_index, (col_key, key) in enumerate(key_map.items()):
                if (
                    deadline is not None
                    and column_index % EVAL_LOG_COLUMN_DEADLINE_CHECK_INTERVAL == 0
                ):
                    deadline.remaining_ms(floor_ms=1)
                value = ""
                status = ""

                if key in input_data:
                    value = get_display_value(input_data[key])
                    status = "success"
                elif key in config:
                    value = config[key]
                    status = "success"
                else:
                    match key:
                        case eval_template.name:
                            value = output
                            status = log.status
                        case "Criteria":
                            value = eval_template.criteria
                        case "Tags":
                            value = eval_template.eval_tags
                        case "Created At":
                            value = log.created_at.strftime("%Y-%m-%d %H:%M:%S")
                        case "Updated At":
                            value = log.updated_at.strftime("%Y-%m-%d %H:%M:%S")
                        case "Evaluation ID":
                            value = str(log.log_id)
                        case "Source":
                            config_source = config.get("source")
                            value = (
                                str(config_source).replace("_", " ").title()
                                if config_source
                                else (
                                    log.source.replace("_", " ").title()
                                    if log.source
                                    else "Unknown"
                                )
                            )
                        case "Evaluation Feedback":
                            value, _explanation = feedback_values()
                        case "Feedback Explanation":
                            _feedback, value = feedback_values()
                        case _:
                            value = ""
                column_config[col_key] = {
                    "cell_value": value,
                    "status": status or "success",
                    "search_results": {},
                }

            column_config["log_id"] = str(log.log_id)
            column_config["input_data_types"] = config.get("input_data_types", {})

            row_data.append(column_config)

        return row_data
    except Exception as e:
        logger.exception(f"Error in populate_log_row_data: {str(e)}")
        raise


def apply_search(row_data, search_query, column_data):
    search_key = search_query.get("key", "")
    search_value = search_query.get("type", ["text", "image", "audio"])

    if not search_key:
        return row_data

    matched_log_ids = set()

    config_map = [col.get("id") for col in column_data if col.get("is_visible", False)]
    if "text" in search_value:
        for item in row_data:
            log_id = item["log_id"] or None
            for key, value in item.items():
                if key not in config_map:
                    continue
                start_index = -1
                if isinstance(value, dict):
                    start_index = (
                        str(value.get("cell_value", "")).lower().find(search_key)
                    )
                else:
                    start_index = str(value).lower().find(search_key)

                if start_index != -1:
                    matched_log_ids.add(log_id)
                    end_index = start_index + len(search_key)
                    item[key].update(
                        {
                            "key_exists": True,
                            "start_index": start_index,
                            "end_index": end_index,
                        }
                    )

    filtered_rows = []
    for row in row_data:
        if row.get("log_id") in matched_log_ids:
            row["key_exists"] = True
            filtered_rows.append(row)

    return filtered_rows


def _build_eval_log_column_config(eval_template, source, column_keys):
    default_config = {
        "is_frozen": None,
        "is_visible": True,
        "status": "completed",
        "source_type": "text",
    }
    data_type = {
        "score": "float",
        "numeric": "float",
        "choices": "text",
        "Pass/Fail": "boolean",
        "reason": "text",
        "datetime": "datetime",
    }
    eval_config = eval_template.config if isinstance(eval_template.config, dict) else {}
    output_type = eval_config.get("output", None)
    if not output_type:
        raise Exception("Output Type missing.")
    column_data = []
    column_index = 1

    def add_special_column(name, extra_fields=None):
        nonlocal column_index
        col = {
            "id": f"column{column_index}",
            "name": name,
            **default_config,
        }
        if extra_fields:
            col.update(extra_fields)
        column_data.append(col)
        column_index += 1

    add_special_column("Evaluation ID")

    for key in column_keys:
        column_data.append(
            {
                "id": f"column{column_index}",
                "name": key,
                "data_type": "text",
                **default_config,
            }
        )
        column_index += 1

    add_special_column(
        eval_template.name,
        {
            "origin_type": SourceChoices.EVALUATION.value,
            "data_type": data_type[output_type],
            "output_type": output_type,
        },
    )
    if eval_template.criteria:
        add_special_column("Criteria", {"is_visible": False})

    add_special_column("Created At", {"is_visible": False, "data_type": "datetime"})
    add_special_column("Source", {"is_visible": False})

    if source == "feedback":
        add_special_column("Evaluation Feedback")
        add_special_column("Feedback Explanation")
    elif source == "logs":
        add_special_column("Evaluation Feedback", {"is_visible": False})
        add_special_column("Feedback Explanation", {"is_visible": False})

    return column_data


def create_column_config_playground(eval_template_id, source):
    eval_template = get_object_or_404(EvalTemplate, id=eval_template_id)
    eval_config = eval_template.config if isinstance(eval_template.config, dict) else {}
    column_keys = eval_config.get("required_keys", [])
    if not column_keys and APICallLog is not None:
        log_query = APICallLog.objects.filter(
            source_id=str(eval_template_id),
            deleted=False,
        )
        if source in {"feedback", "eval_playground"}:
            log_query = log_query.filter(source=source)
        latest_log = log_query.order_by("-created_at").first()
        if latest_log:
            raw_config = latest_log.config
            try:
                log_config = (
                    json.loads(raw_config)
                    if isinstance(raw_config, str)
                    else raw_config
                )
            except json.JSONDecodeError:
                log_config = {}
            if isinstance(log_config, dict):
                mappings = log_config.get("mappings") or {}
                column_keys = log_config.get("required_keys") or []
                if not column_keys and isinstance(mappings, dict):
                    mapped_required_keys = mappings.get("required_keys")
                    if isinstance(mapped_required_keys, list):
                        column_keys = mapped_required_keys
                    else:
                        column_keys = list(mappings.keys())
    return _build_eval_log_column_config(eval_template, source, column_keys)
