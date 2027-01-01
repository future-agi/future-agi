import json
import traceback
from datetime import datetime

import structlog
from django.db.models import Count, Q
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from model_hub.models.develop_dataset import Row
from model_hub.services.error_localizer_service import error_localizer_enabled
from simulate.models import (
    CallExecution,
    CallExecutionSnapshot,
    CallTranscript,
    ChatMessageModel,
    TestExecution,
)
from simulate.selectors.call_transcripts import with_speakers
from simulate.serializers.chat_message import ChatMessageSerializer
from simulate.services.call_provider import (
    call_agent_provider,
    call_provider_label,
    public_provider_call_data,
)
from simulate.services.run_results_v3_scoring import HARNESS_PASSED
from simulate.utils.chat_timeline import (
    ALK_REPORTED_DURATION_MS,
    text_timeline_source,
    wall_window_ms,
)
from simulate.utils.ended_reason import call_metadata_for_answer
from simulate.utils.eval_summary import iter_live_eval_outputs
from simulate.utils.owned_relations import (
    owned_call_scenario_map,
    owned_scenario_graphs,
)
from simulate.utils.processing_outcomes import is_harness_verdict_withheld
from simulate.utils.recording_visibility import (
    RECORDINGS_KEPT_CONTEXT_KEY,
    call_recording_source,
    call_recordings_kept,
    withhold_call_recordings,
    withhold_every_url,
    without_urls,
)
from simulate.utils.scenario_rows import org_cells, org_columns, org_rows
from simulate.utils.template_rows import is_detached_from_template_row
from simulate.utils.test_execution_utils import canonical_scenario_column_name
from tracer.models.observability_provider import ProviderChoices
from tracer.serializers.filters import (
    StrictInputSerializer,
    filter_list_query_param_field,
)

logger = structlog.get_logger(__name__)

# Serializer context key a call's serializer hands its snapshots: whether the
# call's run keeps recordings, so a snapshot need not look it up again.
CALL_RECORDINGS_KEPT_CONTEXT_KEY = "_call_recordings_kept"

# Serializer context key set once asking whether a run keeps recordings has
# failed: the rest of the response is served without them, and not asked again.
_RECORDINGS_KEPT_FAILED_CONTEXT_KEY = "_recordings_kept_failed"

# The fields of a served call that hold its recordings, provider data and
# metadata. Where the call's run keeps no recordings, every URL in them is
# left out too.
_CALL_URL_FIELDS = (
    "recording_url",
    "stereo_recording_url",
    "call_metadata",
    "provider_call_data",
)

# The members an error-localizer finding is known to have, and of those the
# one that names the audio it was found in (its playback URL, times and
# words).
_ERROR_FINDING_KEYS = frozenset(
    {
        "rank",
        "unit_key",
        "reason",
        "improvement",
        "rank_reason",
        "weight",
        "orgSen",
        "orgSegment",
        "orgPatch",
    }
)
_ERROR_FINDING_SOURCE_KEYS = frozenset({"orgSegment"})


def _recordings_kept_in_context(serializer, call) -> bool:
    """Whether the call's run is known to keep recordings, asked through the
    memo in the serializer's context.

    A list serializer's children share their root's context, so a page asks
    once per run test however many rows it has. Only an answer of ``True``
    keeps them. No call to ask about, any other answer, or a lookup that
    fails or runs out of time reads ``False``; a failed lookup is logged by
    its type only and is not asked again for the rest of the context.
    """
    context = serializer.context
    if not isinstance(context, dict):
        context = {}
    if call is None or context.get(_RECORDINGS_KEPT_FAILED_CONTEXT_KEY):
        return False
    memo = context.setdefault(RECORDINGS_KEPT_CONTEXT_KEY, {})
    try:
        return call_recordings_kept(call, memo) is True
    except Exception as exc:
        context[_RECORDINGS_KEPT_FAILED_CONTEXT_KEY] = True
        logger.warning("recordings_kept_lookup_failed", error_type=type(exc).__name__)
        return False


def _emptied(value):
    """An empty value of the same kind: ``{}``, ``[]`` or ``""``, else ``None``."""
    if isinstance(value, dict):
        return {}
    if isinstance(value, (list, tuple)):
        return []
    if isinstance(value, str):
        return ""
    return None


def _withheld_error_analysis(analysis):
    """An error-localizer analysis as served on a call without recordings.

    Its known shape is a dict of finding lists, each finding a dict of the
    members in ``_ERROR_FINDING_KEYS``. Such an analysis is served with each
    finding's ``orgSegment`` left out and every URL in the rest cut out
    (``without_urls``). An analysis of any other shape is not served at all
    (``None``).
    """
    if not isinstance(analysis, dict):
        return None
    findings = {}
    for key, entries in analysis.items():
        if not isinstance(entries, list):
            return None
        served = []
        for entry in entries:
            if not isinstance(entry, dict) or not set(entry) <= _ERROR_FINDING_KEYS:
                return None
            served.append(
                {
                    name: value
                    for name, value in entry.items()
                    if name not in _ERROR_FINDING_SOURCE_KEYS
                }
            )
        findings[key] = served
    return without_urls(findings)


def _withheld_error_localizer_state(state):
    """An error-localizer task, or the state an eval metric merges from one,
    as served on a call without recordings.

    ``input_data`` reads empty, ``error_analysis`` is served as
    ``_withheld_error_analysis`` serves it, and every URL in each other value
    is cut out (``without_urls``). Anything not a dict is not served
    (``None``).
    """
    if not isinstance(state, dict):
        return None
    withheld = {}
    for key, value in state.items():
        if key == "input_data":
            withheld[key] = _emptied(value)
        elif key == "error_analysis":
            withheld[key] = _withheld_error_analysis(value)
        else:
            withheld[key] = without_urls(value)
    return withheld


def _withheld_error_localizer_tasks(tasks) -> list:
    """``error_localizer_tasks`` as served on a call without recordings: each
    task as ``_withheld_error_localizer_state`` serves it. Anything not a
    list of tasks reads empty."""
    if not isinstance(tasks, list):
        return []
    return [
        _withheld_error_localizer_state(task)
        for task in tasks
        if isinstance(task, dict)
    ]


class JsonArrayQueryParamField(serializers.CharField):
    """Parse a JSON-encoded list from query params without accepting objects."""

    class Meta:
        swagger_schema_fields = {
            "type": "string",
            "description": "JSON-encoded array.",
        }

    def to_internal_value(self, data):
        if data in (None, ""):
            return []
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise serializers.ValidationError("Value must be valid JSON.") from exc
        if not isinstance(data, list):
            raise serializers.ValidationError("Value must be a list.")
        return data


class TestExecutionListQuerySerializer(serializers.Serializer):
    search = serializers.CharField(required=False, allow_blank=True, default="")
    status = serializers.CharField(required=False, allow_blank=True, default="")
    page = serializers.IntegerField(required=False, min_value=1)
    # A large `limit` is accepted; the paginator clamps it to its own cap.
    limit = serializers.IntegerField(required=False, min_value=1)


class ExecutionDetailQuerySerializer(StrictInputSerializer):
    search = serializers.CharField(required=False, allow_blank=True, default="")
    filters = filter_list_query_param_field(required=False, default=list)
    row_groups = JsonArrayQueryParamField(required=False, default=list)
    group_keys = JsonArrayQueryParamField(required=False, default=list)
    page = serializers.IntegerField(required=False, default=1, min_value=1)
    limit = serializers.IntegerField(required=False, default=30, min_value=1)


class CallTranscriptSerializer(serializers.ModelSerializer):
    """Serializer for CallTranscript model"""

    start_time_seconds = serializers.SerializerMethodField()
    end_time_seconds = serializers.SerializerMethodField()
    speaker_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True
    )
    actor_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True, allow_null=True
    )

    class Meta:
        model = CallTranscript
        fields = [
            "id",
            "speaker_role",
            "speaker_name",
            "actor_id",
            "content",
            "start_time_ms",
            "start_time_seconds",
            "end_time_ms",
            "end_time_seconds",
            "confidence_score",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def get_start_time_seconds(self, obj):
        """Convert start_time_ms to seconds, aligned to recording t=0."""
        if obj.start_time_ms is not None:
            offset = self.context.get("recording_offset_ms", 0)
            return round((obj.start_time_ms + offset) / 1000, 3)
        return None

    def get_end_time_seconds(self, obj):
        """Convert end_time_ms to seconds, aligned to recording t=0."""
        if obj.end_time_ms is not None and obj.end_time_ms > 0:
            offset = self.context.get("recording_offset_ms", 0)
            return round((obj.end_time_ms + offset) / 1000, 3)
        return None


class CallTranscriptResponseSerializer(serializers.Serializer):
    """Response serializer for transcripts under one call execution."""

    call_execution_id = serializers.UUIDField(read_only=True)
    phone_number = serializers.CharField(read_only=True, allow_null=True)
    status = serializers.CharField(read_only=True)
    transcripts = CallTranscriptSerializer(many=True, read_only=True)
    total_transcripts = serializers.IntegerField(read_only=True)


class TestExecutionTranscriptCallSerializer(CallTranscriptResponseSerializer):
    """Transcript bundle for one call inside a test execution."""

    scenario_name = serializers.CharField(read_only=True, allow_null=True)


class TestExecutionTranscriptsResponseSerializer(serializers.Serializer):
    """Response serializer for all transcripts inside a test execution."""

    test_execution_id = serializers.UUIDField(read_only=True)
    calls = TestExecutionTranscriptCallSerializer(many=True, read_only=True)
    total_calls = serializers.IntegerField(read_only=True)
    total_transcripts = serializers.IntegerField(read_only=True)


class CallBranchAnalysisResponseSerializer(serializers.Serializer):
    """Response serializer for branch-analysis inspection."""

    call_execution_id = serializers.UUIDField(read_only=True)
    scenario_id = serializers.UUIDField(read_only=True, allow_null=True)
    scenario_name = serializers.CharField(read_only=True, allow_null=True)
    analysis = serializers.DictField(read_only=True)
    analyzed_at = serializers.DateTimeField(read_only=True)


class CallBranchDeviationCreateResponseSerializer(serializers.Serializer):
    """Response serializer for creating branch deviation graph objects."""

    call_execution_id = serializers.UUIDField(read_only=True)
    scenario_graph_id = serializers.UUIDField(read_only=True)
    deviation_data = serializers.DictField(read_only=True)
    message = serializers.CharField(read_only=True)


class _PublicCallDataSerializer(serializers.ModelSerializer):
    def to_representation(self, instance):
        result = super().to_representation(instance)
        if "provider_call_data" in result:
            result["provider_call_data"] = public_provider_call_data(
                result["provider_call_data"]
            )
        return result


class CallExecutionSnapshotSerializer(_PublicCallDataSerializer):
    """Serializer for CallExecutionSnapshot model"""

    # Return customer_call_id from parent CallExecution for frontend compatibility
    service_provider_call_id = serializers.SerializerMethodField()

    def get_service_provider_call_id(self, obj):
        """Get customer_call_id from the parent CallExecution"""
        if obj.call_execution:
            return obj.call_execution.customer_call_id
        return None

    class Meta:
        model = CallExecutionSnapshot
        fields = [
            "id",
            "snapshot_timestamp",
            "rerun_type",
            "service_provider_call_id",
            "status",
            "started_at",
            "completed_at",
            "ended_at",
            "duration_seconds",
            "recording_url",
            "stereo_recording_url",
            "cost_cents",
            "stt_cost_cents",
            "llm_cost_cents",
            "tts_cost_cents",
            "call_summary",
            "ended_reason",
            "overall_score",
            "response_time_ms",
            "assistant_id",
            "customer_number",
            "call_type",
            "message_count",
            "transcript_available",
            "recording_available",
            "eval_outputs",
            "transcripts",
            "analysis_data",
            "evaluation_data",
            "provider_call_data",
            "avg_agent_latency_ms",
            "user_interruption_count",
            "user_interruption_rate",
            "user_wpm",
            "bot_wpm",
            "talk_ratio",
            "ai_interruption_count",
            "ai_interruption_rate",
            "avg_stop_time_after_interruption_ms",
            "conversation_metrics_data",
        ]
        read_only_fields = ["id", "snapshot_timestamp"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # A snapshot is a copy of its call: where the call's run is not known
        # to keep recordings, it serves none either, no URL in any of its
        # fields, and no recording as available. The call's serializer passes
        # its own answer; on its own, the snapshot's call is asked.
        kept = self.context.get(CALL_RECORDINGS_KEPT_CONTEXT_KEY)
        if kept is None:
            kept = _recordings_kept_in_context(
                self, getattr(instance, "call_execution", None)
            )
        if kept is not True:
            withhold_call_recordings(data)
            withhold_every_url(data)
            if "recording_available" in data:
                data["recording_available"] = False
        return data


class CallExecutionEvalMetricSerializer(serializers.Serializer):
    """One entry of ``eval_metrics``. All fields optional; pending evals emit ``{}``."""

    id = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    value = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text="number | bool | string | list[string] | null",
    )
    reason = serializers.CharField(allow_blank=True, required=False)
    type = serializers.CharField(allow_blank=True, required=False)
    template_type = serializers.CharField(
        allow_blank=True, allow_null=True, required=False
    )
    kind = serializers.ChoiceField(
        choices=["evaluation", "sub_goal"],
        required=False,
        help_text="Set on the v3 call detail: a sub-goal check or an evaluation",
    )
    visible = serializers.BooleanField(required=False)
    error = serializers.BooleanField(required=False)
    status = serializers.CharField(allow_blank=True, required=False)
    skipped = serializers.BooleanField(required=False)
    removed = serializers.BooleanField(
        required=False,
        help_text=(
            "Present and true only when the eval was removed from the "
            "environment; a live eval's verdict omits the key entirely."
        ),
    )
    error_localizer = serializers.BooleanField(required=False)
    error_analysis = serializers.JSONField(required=False, allow_null=True)
    error_localizer_status = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    error_localizer_message = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    selected_input_key = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    input_data = serializers.JSONField(required=False, allow_null=True)
    input_types = serializers.JSONField(required=False, allow_null=True)


class CallExecutionErrorLocalizerTaskSerializer(serializers.Serializer):
    """One entry in ``error_localizer_tasks``."""

    task_id = serializers.CharField()
    eval_config_id = serializers.CharField(allow_null=True, allow_blank=True)
    status = serializers.CharField(allow_blank=True)
    eval_result = serializers.JSONField(allow_null=True)
    eval_explanation = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    input_data = serializers.JSONField(allow_null=True, required=False)
    input_keys = serializers.ListField(
        child=serializers.CharField(), allow_empty=True, required=False
    )
    input_types = serializers.JSONField(allow_null=True, required=False)
    rule_prompt = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    error_analysis = serializers.JSONField(allow_null=True, required=False)
    selected_input_key = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    error_message = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    created_at = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    updated_at = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )


def _normalize_eval_value(value, output_type):
    """Normalize evaluation result values for the frontend.

    For ``output_type == "choices"`` the stored value is the LLM's single
    selected category (a string). The run-detail grid renders choice cells as
    a list of Chip components and expects an iterable, so wrap bare scalars in
    a single-element list. Values that are already lists, None, or for other
    output types are returned unchanged.
    """
    if output_type == "choices" and isinstance(value, dict):
        choices = value.get("choices")
        if isinstance(choices, list):
            return choices
        choice = value.get("choice")
        return [choice] if choice is not None else []
    if output_type == "choices" and value is not None and not isinstance(value, list):
        return [value]
    return value


def _execution_organization_id(call_execution):
    """The organization of the call's own run test; None when it has none.

    Only a ``CallExecution`` instance carries one. A plain dict (a grouping
    row) gives None, so ``get_scenario_columns``' per-row fallback reads
    nothing for it: grouped rows already return ``{}``, and no caller passes
    any other dict today. A new dict caller must pass a model instance, or
    prefetch its rows into ``rows_map`` from its own organization.
    """
    test_execution = getattr(call_execution, "test_execution", None)
    run_test = getattr(test_execution, "run_test", None)
    return getattr(run_test, "organization_id", None)


class CallExecutionDetailSerializer(serializers.ModelSerializer):
    """Serializer for CallExecution model with new payload structure"""

    test_execution_id = serializers.UUIDField(read_only=True)
    timestamp = serializers.DateTimeField(source="updated_at", read_only=True)
    call_type = serializers.SerializerMethodField()
    duration = serializers.SerializerMethodField()
    reported_duration_ms = serializers.SerializerMethodField()
    text_timeline_source = serializers.SerializerMethodField()
    start_time = serializers.SerializerMethodField()
    transcript = serializers.SerializerMethodField()
    scenario = serializers.SerializerMethodField(allow_null=True)
    overall_score = serializers.SerializerMethodField()
    response_time = serializers.SerializerMethodField()
    audio_url = serializers.URLField(source="recording_url", read_only=True)
    recordings = serializers.SerializerMethodField()
    customer_name = serializers.CharField(source="customer_number", read_only=True)
    eval_outputs = serializers.SerializerMethodField()
    session_id = serializers.SerializerMethodField()
    # Return customer_call_id as service_provider_call_id for frontend compatibility
    service_provider_call_id = serializers.CharField(
        source="customer_call_id", read_only=True
    )
    source_scenario_key = serializers.SerializerMethodField()
    harness_outcome_status = serializers.SerializerMethodField()
    trial_index = serializers.SerializerMethodField()
    persona_attribution = serializers.SerializerMethodField()

    # New fields for simulator and agent definition used in this execution
    simulator_agent_name = serializers.CharField(
        source="test_execution.simulator_agent.name", read_only=True
    )
    simulator_agent_id = serializers.UUIDField(
        source="test_execution.simulator_agent.id", read_only=True
    )
    agent_definition_used_name = serializers.CharField(
        source="test_execution.agent_definition.agent_name", read_only=True
    )
    agent_definition_used_id = serializers.UUIDField(
        source="test_execution.agent_definition.id", read_only=True
    )

    # Dynamic evaluation metrics - these will be populated based on eval_configs
    eval_metrics = serializers.SerializerMethodField()

    # Dynamic scenario columns - these will be populated based on scenarios
    scenario_columns = serializers.SerializerMethodField()

    # Graph-related field
    scenario_id = serializers.SerializerMethodField()
    scenario_graph = serializers.SerializerMethodField()
    scenario_graph_id = serializers.SerializerMethodField()

    # Provider used for this call (e.g. "vapi", "retell", "livekit_bridge")
    provider = serializers.SerializerMethodField()
    provider_label = serializers.SerializerMethodField(
        help_text="The provider's display name, on a single call's detail only."
    )

    # Conversation metrics fields
    avg_agent_latency = serializers.IntegerField(
        source="avg_agent_latency_ms", read_only=True
    )
    avg_stop_time_after_interruption = serializers.IntegerField(
        source="avg_stop_time_after_interruption_ms", read_only=True
    )

    # Chat metrics fields (from conversation_metrics_data)
    total_tokens = serializers.SerializerMethodField()
    input_tokens = serializers.SerializerMethodField()
    output_tokens = serializers.SerializerMethodField()
    avg_latency_ms = serializers.SerializerMethodField()
    turn_count = serializers.SerializerMethodField()
    agent_talk_percentage = serializers.SerializerMethodField()
    csat_score = serializers.SerializerMethodField()
    processing_skipped = serializers.SerializerMethodField()
    processing_skip_reason = serializers.SerializerMethodField()
    ttfw_ms = serializers.SerializerMethodField()
    media_connected_offset_ms = serializers.SerializerMethodField()
    provider_end_reason = serializers.SerializerMethodField()

    # Rerun snapshots field - only show call_and_eval reruns
    rerun_snapshots = serializers.SerializerMethodField()

    # Snapshot metadata fields (for when this is a snapshot)
    is_snapshot = serializers.SerializerMethodField()
    snapshot_timestamp = serializers.SerializerMethodField()
    rerun_type = serializers.SerializerMethodField()
    original_call_execution_id = serializers.SerializerMethodField()

    class Meta:
        model = CallExecution
        fields = [
            "id",
            "service_provider_call_id",
            "session_id",
            "timestamp",
            "call_type",
            "status",
            "duration",
            "duration_seconds",
            "reported_duration_ms",
            "text_timeline_source",
            "start_time",
            "transcript",
            "scenario",
            "overall_score",
            "response_time",
            "response_time_ms",
            "audio_url",
            "customer_name",
            "eval_outputs",
            "eval_metrics",
            "scenario_columns",
            "ended_reason",
            "simulator_agent_name",
            "simulator_agent_id",
            "agent_definition_used_name",
            "agent_definition_used_id",
            "call_summary",
            "recordings",
            "test_execution_id",
            "scenario_id",
            "source_scenario_key",
            "trial_index",
            "harness_outcome_status",
            "persona_attribution",
            "scenario_graph",
            "scenario_graph_id",
            # Conversation metrics fields
            "avg_agent_latency",
            "avg_agent_latency_ms",
            "user_interruption_count",
            "user_interruption_rate",
            "user_wpm",
            "bot_wpm",
            "talk_ratio",
            "ai_interruption_count",
            "ai_interruption_rate",
            "avg_stop_time_after_interruption",
            # Chat metrics fields
            "total_tokens",
            "input_tokens",
            "output_tokens",
            "avg_latency_ms",
            "turn_count",
            "agent_talk_percentage",
            "csat_score",
            "processing_skipped",
            "processing_skip_reason",
            "ttfw_ms",
            "media_connected_offset_ms",
            "provider_end_reason",
            # Rerun snapshots
            "rerun_snapshots",
            # Snapshot metadata fields
            "is_snapshot",
            "snapshot_timestamp",
            "rerun_type",
            "original_call_execution_id",
            "tool_outputs",
            "cost_cents",
            "customer_cost_cents",
            "customer_cost_breakdown",
            "customer_latency_metrics",
            "customer_call_id",
            "simulation_call_type",
            "provider",
            "provider_label",
            "phone_number",
        ]
        read_only_fields = ["id", "timestamp"]

    def _recordings_kept(self, obj) -> bool:
        return _recordings_kept_in_context(self, obj)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Where the call's run is not known to keep recordings, ``audio_url``
        # and ``recordings`` read empty and no recording URL of the call (its
        # own fields, provider data and metadata) is served in any other
        # field, its rerun snapshots included.
        if not self._recordings_kept(instance):
            withhold_call_recordings(data, call_recording_source(instance))
        if "call_metadata" in data:
            # Where the end reason came from, and secrets, are not sent; every
            # other key is sent as stored.
            data["call_metadata"] = call_metadata_for_answer(data["call_metadata"])
        return data

    def get_source_scenario_key(self, obj):
        return (obj.call_metadata or {}).get("harness_scenario_key")

    def get_harness_outcome_status(self, obj):
        metadata = obj.call_metadata if isinstance(obj.call_metadata, dict) else {}
        status = metadata.get("harness_outcome_status")
        if (
            is_harness_verdict_withheld(metadata)
            and str(status or "").strip().lower() in HARNESS_PASSED
        ):
            return None
        return status

    def get_trial_index(self, obj):
        return (obj.call_metadata or {}).get("harness_trial_index")

    def get_persona_attribution(self, obj):
        metadata = obj.call_metadata if isinstance(obj.call_metadata, dict) else {}
        return metadata.get("persona_attribution")

    def get_session_id(self, obj):
        """
        Return session_id (if present) from the dataset Row.metadata for this call execution.

        Optimized: expects a precomputed mapping in serializer context:
        - context["row_session_id_map"] = { "<row_uuid>": "<session_id>" }
        """
        row_session_id_map = (
            self.context.get("row_session_id_map", {})
            if hasattr(self, "context") and self.context
            else {}
        )

        # Model instances
        row_id = getattr(obj, "row_id", None)
        if (
            not row_id
            and hasattr(obj, "call_metadata")
            and isinstance(obj.call_metadata, dict)
        ):
            row_id = obj.call_metadata.get("row_id")
        return row_session_id_map.get(str(row_id)) if row_id else None

    def get_recordings(self, obj):
        """Return combined/stereo/customer/assistant URLs; model fields first, provider_call_data fallback.

        With a stereo URL, ``stereo_channels`` names the role on each channel.
        """
        if not self.context.get("detail_mode", True):
            return {}

        # Asked before any track is read, so the provider fallback below
        # never fetches one for a run that keeps no recordings.
        if not self._recordings_kept(obj):
            return {}

        simulation_call_type = getattr(obj, "simulation_call_type", None)
        if (
            simulation_call_type == CallExecution.SimulationCallType.TEXT
            or self._is_chat_simulation(obj)
        ):
            return {}

        pcd = (
            obj.provider_call_data
            if hasattr(obj, "provider_call_data")
            and isinstance(obj.provider_call_data, dict)
            else {}
        )

        # Per-channel recording URLs live under <provider>.recording for whatever
        # provider produced the call (vapi, livekit, ...). Read the shortcut from
        # whichever bucket carries a "recording" dict — not just vapi — so
        # LiveKit's per-channel customer/assistant tracks surface here too.
        shortcut = {}
        for bucket in pcd.values():
            if isinstance(bucket, dict) and isinstance(bucket.get("recording"), dict):
                shortcut = bucket["recording"]
                break

        recordings: dict = {}
        # Model fields (FAGI-rehosted S3 URLs) win, then the provider shortcut.
        combined = obj.recording_url or shortcut.get("combined")
        if combined:
            recordings["combined"] = combined
        stereo = obj.stereo_recording_url or shortcut.get("stereo")
        if stereo:
            recordings["stereo"] = stereo
        if shortcut.get("customer"):
            recordings["customer"] = shortcut["customer"]
        if shortcut.get("assistant"):
            recordings["assistant"] = shortcut["assistant"]

        # Hosted harness artifacts are re-hosted by the platform rather than
        # nested in provider_call_data.  Surface all available tracks through
        # the same recording shape consumed by the existing drawer.
        call_metadata = (
            obj.call_metadata
            if hasattr(obj, "call_metadata") and isinstance(obj.call_metadata, dict)
            else {}
        )
        hosted = call_metadata.get("hosted_harness_artifacts") or {}
        hosted_track_kinds = {
            "combined": "recording_combined",
            "stereo": "recording_stereo",
            "customer": "recording_customer",
            "assistant": "recording_assistant",
        }
        # Hosted per-speaker tracks are already labelled the way they are shown.
        hosted_speaker_tracks = False
        for track, artifact_kind in hosted_track_kinds.items():
            artifact = hosted.get(artifact_kind)
            if (
                track not in recordings
                and isinstance(artifact, dict)
                and artifact.get("url")
            ):
                recordings[track] = artifact["url"]
                if track in ("customer", "assistant"):
                    hosted_speaker_tracks = True

        if not recordings and isinstance(pcd.get(ProviderChoices.VAPI.value), dict):
            from simulate.utils.session_comparison import (
                fetch_simulated_call_recordings,
            )

            fallback = fetch_simulated_call_recordings(obj)
            for track, source in (
                ("combined", "mono_combined"),
                ("stereo", "stereo"),
                ("customer", "mono_customer"),
                ("assistant", "mono_assistant"),
            ):
                if url := fallback.get(source):
                    recordings[track] = url

        if isinstance(recordings, dict) and recordings:
            from simulate.utils.speaker_roles import SpeakerRoleResolver

            provider = SpeakerRoleResolver.detect_provider(
                getattr(obj, "provider_call_data", None),
                call_metadata=call_metadata,
            )
            is_outbound = SpeakerRoleResolver.detect_is_outbound(obj)
            if not hosted_speaker_tracks and SpeakerRoleResolver.is_simulator(
                "assistant", provider=provider, is_outbound=is_outbound
            ):
                recordings = {
                    **recordings,
                    "assistant": recordings.get("customer"),
                    "customer": recordings.get("assistant"),
                }
            if stereo_url := recordings.get("stereo"):
                recordings["stereo_channels"] = (
                    SpeakerRoleResolver.stereo_channel_roles(
                        stereo_url,
                        call_metadata,
                        provider=provider,
                        is_outbound=is_outbound,
                    )
                )
        return recordings or {}

    def get_provider(self, obj):
        return call_agent_provider(obj)

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_provider_label(self, obj) -> str | None:
        return call_provider_label(obj) if self.context.get("detail_mode") else None

    def get_call_type(self, obj):
        """
        Determines the call type ('Inbound' or 'Outbound') from the call_metadata.
        """
        INBOUND = "Inbound"
        OUTBOUND = "Outbound"

        if hasattr(obj, "call_metadata") and isinstance(obj.call_metadata, dict):
            call_direction = obj.call_metadata.get("call_direction")
            if call_direction == "outbound":
                return OUTBOUND
            elif call_direction == "inbound":
                return INBOUND

        return INBOUND

    def _get_chat_messages_prefetch_aware(self, obj):
        """
        Return chat messages for this call execution, using prefetched data when available.
        """
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "chat_messages" in obj._prefetched_objects_cache
        ):
            return list(obj._prefetched_objects_cache["chat_messages"])
        return list(obj.chat_messages.order_by(*ChatMessageModel.TRANSCRIPT_ORDER))

    def _get_first_last_chat_message_times(self, obj):
        """
        Return (first_created_at, last_created_at) for chat messages on this call execution.
        """
        chat_messages = self._get_chat_messages_prefetch_aware(obj)
        if not chat_messages:
            return None, None

        chat_messages_sorted = sorted(
            chat_messages,
            key=lambda m: m.created_at if m.created_at else datetime.min,
        )
        first_msg = chat_messages_sorted[0] if chat_messages_sorted else None
        last_msg = chat_messages_sorted[-1] if chat_messages_sorted else None
        first_time = (
            first_msg.created_at if first_msg and first_msg.created_at else None
        )
        last_time = last_msg.created_at if last_msg and last_msg.created_at else None
        return first_time, last_time

    def _is_chat_simulation(self, obj):
        """Check if this call execution is a chat/text simulation (agent-based or prompt-based)."""
        # The executed call is authoritative. Hosted harness runs may reuse an
        # AgentDefinition whose legacy/default type is text while projecting a
        # real voice call. Falling through to that stale definition hides voice
        # duration and recordings from the call-details response.
        simulation_call_type = getattr(obj, "simulation_call_type", None)
        if simulation_call_type is not None:
            return simulation_call_type == CallExecution.SimulationCallType.TEXT
        if not hasattr(obj, "test_execution") or not obj.test_execution:
            return False
        run_test = obj.test_execution.run_test
        agent_definition = run_test.agent_definition
        agent_type = agent_definition.agent_type if agent_definition else None
        return agent_type == "text" or run_test.source_type == "prompt"

    def _has_visual_evidence(self, obj):
        """Return True when the call carries browser/desktop visual replay artifacts."""
        meta = getattr(obj, "call_metadata", None)
        if not isinstance(meta, dict):
            return False
        visual = meta.get("alk_visual_artifacts")
        return isinstance(visual, dict) and bool(visual)

    def get_text_timeline_source(self, obj) -> str | None:
        return text_timeline_source(obj)

    def get_reported_duration_ms(self, obj) -> int | None:
        metadata = getattr(obj, "call_metadata", None)
        if not isinstance(metadata, dict):
            return None
        if text_timeline_source(obj) == "alk_result":
            duration = metadata.get(ALK_REPORTED_DURATION_MS)
        else:
            receipt = metadata.get("hosted_harness_receipt")
            call = receipt.get("call") if isinstance(receipt, dict) else None
            duration = call.get("duration_ms") if isinstance(call, dict) else None
        if isinstance(duration, str):
            try:
                duration = int(duration)
            except ValueError:
                return None
        if isinstance(duration, bool) or not isinstance(duration, int):
            return None
        return duration if duration >= 0 else None

    def get_duration(self, obj):
        """Calculate duration in seconds from duration_seconds / timestamps, or chat messages for chat agents."""
        # Handle grouped/flattened data
        if isinstance(obj, dict):
            duration = obj.get("duration_seconds")
            return round(duration, 2) if duration is not None else None

        # Browser/desktop visual trials record transcripts in a single batch at ingestion, so
        # message-timestamp diffs collapse to ~0s; prefer explicit duration_seconds or wall-clock delta.
        if self._has_visual_evidence(obj):
            duration = getattr(obj, "duration_seconds", None)
            if duration is not None:
                return round(duration, 2)
            started = getattr(obj, "started_at", None)
            ended = getattr(obj, "ended_at", None) or getattr(obj, "completed_at", None)
            if started and ended:
                return round(max(0.0, (ended - started).total_seconds()), 2)
            return None

        # For chat/prompt-based agents, calculate duration from chat messages (last msg time - first msg time)
        if self._is_chat_simulation(obj):
            direct = text_timeline_source(obj) == "alk_result"
            if direct and self.get_reported_duration_ms(obj) is None:
                elapsed = wall_window_ms(obj.started_at, obj.ended_at)
                if elapsed is not None:
                    return elapsed / 1000
            first_time, last_time = self._get_first_last_chat_message_times(obj)
            if first_time and last_time:
                duration_delta = last_time - first_time
                seconds = round(duration_delta.total_seconds(), 2)
                if seconds > 0 or getattr(obj, "duration_seconds", None) in (None, 0):
                    return seconds
            duration = getattr(obj, "duration_seconds", None)
            if duration is not None:
                return round(duration, 2)
            return None

        # For voice agents, use duration_seconds field
        if hasattr(obj, "duration_seconds"):
            duration = obj.duration_seconds
            return round(duration, 2) if duration is not None else None
        return None

    def get_start_time(self, obj):
        """Get start time from started_at or first chat message for chat agents"""
        # Handle grouped/flattened data
        if isinstance(obj, dict):
            return obj.get("started_at")

        # For chat/prompt-based agents, use first chat message's created_at
        if self._is_chat_simulation(obj):
            first_time, _ = self._get_first_last_chat_message_times(obj)
            return first_time

        # For voice agents, use started_at field
        return obj.started_at if hasattr(obj, "started_at") else None

    def get_transcript(self, obj):
        """Get transcripts excluding those with 'unknown' role.
        Skipped when detail_mode=False (list view) to reduce response size."""
        if not self.context.get("detail_mode", True):
            return []

        simulation_call_type = getattr(obj, "simulation_call_type", None)

        if (
            simulation_call_type is not None
            and simulation_call_type == CallExecution.SimulationCallType.TEXT
        ):
            if hasattr(obj, "chat_messages"):
                chat_messages = sorted(
                    self._get_chat_messages_prefetch_aware(obj),
                    key=lambda m: (
                        m.created_at is None,
                        m.created_at,
                        m.receipt_ordinal is None,
                        m.receipt_ordinal,
                        str(m.pk),
                    ),
                )
                return ChatMessageSerializer(chat_messages, many=True).data
            return []

        # Filter out transcripts with 'unknown' speaker role
        prefetched_transcripts = getattr(obj, "__dict__", {}).get("visible_transcripts")
        if prefetched_transcripts is not None:
            filtered_transcripts = prefetched_transcripts
        elif hasattr(obj, "transcripts"):
            filtered_transcripts = with_speakers(
                obj.transcripts.exclude(speaker_role=CallTranscript.SpeakerRole.UNKNOWN)
            )
        else:
            return []

        call_metadata = getattr(obj, "call_metadata", None) or {}
        offset = call_metadata.get("recording_offset_ms", 0)
        from simulate.utils.speaker_roles import SpeakerRoleResolver

        rows = CallTranscriptSerializer(
            filtered_transcripts,
            many=True,
            context={"recording_offset_ms": offset},
        ).data
        # Pending calls commonly have neither transcripts nor provider data.
        # Resolve only when there are roles to align; nonempty transcripts
        # still diagnose missing/unsupported provider metadata.
        if not rows:
            return []
        return SpeakerRoleResolver.align_transcript_rows(
            rows,
            provider=SpeakerRoleResolver.detect_provider(
                getattr(obj, "provider_call_data", None),
                call_metadata=call_metadata,
            ),
            is_outbound=SpeakerRoleResolver.detect_is_outbound(obj),
        )

    def get_response_time(self, obj):
        """Convert response_time_ms to seconds"""
        # Handle both model instances and dictionaries (from grouping)
        if hasattr(obj, "response_time_ms"):
            response_time_ms = obj.response_time_ms
        else:
            response_time_ms = (
                obj.get("response_time_ms") if isinstance(obj, dict) else None
            )

        if response_time_ms is not None:
            return round(response_time_ms / 1000, 3)
        return None

    def get_eval_outputs(self, obj):
        """Get evaluation outputs in a structured format"""
        # Handle both model instances and dictionaries (from grouping)
        if hasattr(obj, "eval_outputs"):
            eval_outputs = obj.eval_outputs
        else:
            eval_outputs = obj.get("eval_outputs") if isinstance(obj, dict) else {}

        # For grouped results, return empty dict as eval outputs are not available
        if isinstance(obj, dict) and "count" in obj:
            return {}

        if not eval_outputs:
            return {}

        eval_configs = (
            self.context.get("eval_configs")
            if hasattr(self, "context") and self.context
            else None
        )
        # ``mark_removed_only``: the caller wants only the removed-marker
        # stamped, with every other effect of an ``eval_configs`` context
        # switched off, so ``iter_live_eval_outputs`` is skipped and a key
        # with no config row is still returned, as with no context at all.
        mark_removed_only = bool(
            self.context.get("mark_removed_only")
            if hasattr(self, "context") and self.context
            else False
        )
        if eval_configs is None:
            logger.debug(
                "eval_outputs_serialized_without_live_config_context",
                method="get_eval_outputs",
            )
        eval_items = (
            eval_outputs.items()
            if eval_configs is None or mark_removed_only
            else iter_live_eval_outputs(eval_outputs, eval_configs)
        )

        structured_outputs = {}
        for eval_id, eval_data in eval_items:
            if isinstance(eval_data, dict):
                if eval_data.get("status") == "pending":
                    structured_outputs[eval_id] = {}
                    continue
                raw_error = eval_data.get("error")
                is_error = bool(raw_error is True or raw_error == "error") or (
                    eval_data.get("status") == "error"
                )
                eval_config = (eval_configs or {}).get(eval_id)
                structured_outputs[eval_id] = {
                    "value": _normalize_eval_value(
                        eval_data.get("output"),
                        eval_data.get("output_type", ""),
                    ),
                    "reason": eval_data.get("reason", ""),
                    "type": eval_data.get("output_type", ""),
                    "name": eval_data.get("name", ""),
                    "error": is_error,
                    "status": eval_data.get(
                        "status", "error" if is_error else "completed"
                    ),
                    "skipped": bool(eval_data.get("skipped", False))
                    or eval_data.get("status") == "skipped",
                }
                # The eval was removed from the environment after this
                # verdict was stored; the verdict is shown, marked, never
                # hidden or rewritten. A live eval's verdict carries no
                # "removed" key. ``getattr`` also covers harness-native rows,
                # which have no config object.
                if getattr(eval_config, "deleted", False):
                    structured_outputs[eval_id]["removed"] = True

        return structured_outputs

    @swagger_serializer_method(
        serializer_or_field=serializers.DictField(
            child=CallExecutionEvalMetricSerializer()
        )
    )
    def get_eval_metrics(self, obj):
        """Get evaluation metrics in a format suitable for the UI"""
        # Handle both model instances and dictionaries (from grouping)
        if hasattr(obj, "eval_outputs"):
            eval_outputs = obj.eval_outputs
        else:
            eval_outputs = obj.get("eval_outputs") if isinstance(obj, dict) else {}

        # For grouped results, return empty dict as eval metrics are not available
        if isinstance(obj, dict) and "count" in obj:
            return {}

        if not eval_outputs:
            return {}

        eval_configs = (
            self.context.get("eval_configs")
            if hasattr(self, "context") and self.context
            else None
        )
        # See ``get_eval_outputs``'s ``mark_removed_only`` comment: this
        # surface needs the marker only, with ``template_type``, the
        # error-localizer lookup, and the ``eval_config.name`` fallback all
        # switched off, so it stays unchanged from the no-context branch
        # except for the added ``"removed": true`` keys.
        mark_removed_only = bool(
            self.context.get("mark_removed_only")
            if hasattr(self, "context") and self.context
            else False
        )
        visible_eval_template_ids = (
            self.context.get("visible_eval_template_ids")
            if hasattr(self, "context") and self.context
            else None
        )
        if eval_configs is None:
            logger.debug(
                "eval_outputs_serialized_without_live_config_context",
                method="get_eval_metrics",
            )
        eval_items = (
            eval_outputs.items()
            if eval_configs is None or mark_removed_only
            else iter_live_eval_outputs(eval_outputs, eval_configs)
        )

        metrics = {}
        for eval_id, eval_data in eval_items:
            if isinstance(eval_data, dict):
                if eval_data.get("status") == "pending":
                    metrics[eval_id] = {}
                    continue
                raw_error = eval_data.get("error")
                is_error = bool(raw_error is True or raw_error == "error") or (
                    eval_data.get("status") == "error"
                )
                eval_config = (eval_configs or {}).get(eval_id)
                metrics[eval_id] = {
                    "id": eval_id,
                    "name": eval_data.get(
                        "name",
                        (
                            ""
                            if mark_removed_only
                            else (eval_config.name if eval_config else "")
                        ),
                    ),
                    "value": _normalize_eval_value(
                        eval_data.get("output"),
                        eval_data.get("output_type", ""),
                    ),
                    "reason": eval_data.get("reason", ""),
                    "type": eval_data.get("output_type", ""),
                    "template_type": (
                        None
                        if mark_removed_only
                        else (
                            getattr(eval_config.eval_template, "template_type", None)
                            if eval_config
                            and getattr(eval_config, "eval_template", None)
                            and (
                                visible_eval_template_ids is None
                                or str(eval_config.eval_template_id)
                                in visible_eval_template_ids
                            )
                            else None
                        )
                    ),
                    "visible": True,  # Default to visible
                    "error": is_error,
                    "status": eval_data.get(
                        "status", "error" if is_error else "completed"
                    ),
                    "skipped": bool(eval_data.get("skipped", False))
                    or eval_data.get("status") == "skipped",
                    "error_localizer": (
                        False
                        if mark_removed_only
                        else error_localizer_enabled(eval_config)
                    ),
                }
                # Same marker as the eval_outputs projection above.
                if getattr(eval_config, "deleted", False):
                    metrics[eval_id]["removed"] = True

        call_execution_id = getattr(obj, "id", None)
        enabled_eval_config_ids = [
            k for k, m in metrics.items() if m.get("error_localizer")
        ]
        if call_execution_id and enabled_eval_config_ids:
            ctx = self.context if hasattr(self, "context") and self.context else {}
            state_by_call = ctx.get("error_localizer_state_by_call")
            if state_by_call is not None:
                raw_state = state_by_call.get(str(call_execution_id), {})
                enabled_set = set(enabled_eval_config_ids)
                state_by_eval_config = {
                    k: v for k, v in raw_state.items() if k in enabled_set
                }
            else:
                from model_hub.selectors.error_localizer import (
                    get_error_localizer_state_by_eval_config,
                )

                request = ctx.get("request")
                # A shared link has no request workspace; it passes its own.
                workspace = ctx.get("workspace") or (
                    getattr(request, "workspace", None) if request else None
                )
                state_by_eval_config = get_error_localizer_state_by_eval_config(
                    call_execution_id, enabled_eval_config_ids, workspace
                )
            # The merged task state is served as the call's other fields are:
            # where its run is not known to keep recordings, without them.
            kept = self._recordings_kept(obj) if state_by_eval_config else True
            for eval_config_id, el_state in state_by_eval_config.items():
                metric = metrics.get(eval_config_id)
                if metric:
                    if kept:
                        metric.update(el_state)
                    else:
                        metric.update(_withheld_error_localizer_state(el_state) or {})

        return metrics

    def get_scenario_columns(self, obj):
        """Get scenario columns data based on scenario type"""
        # Handle both model instances and dictionaries (from grouping)
        if hasattr(obj, "call_metadata"):
            call_metadata = obj.call_metadata or {}
        else:
            call_metadata = obj.get("call_metadata") if isinstance(obj, dict) else {}

        # For grouped results, return empty dict as scenario columns are not available
        if isinstance(obj, dict) and "count" in obj:
            return {}

        # Reconciled external calls must never leak unrelated template row cells.
        if is_detached_from_template_row(call_metadata, obj):
            row_data = call_metadata.get("row_data")
            if not isinstance(row_data, dict):
                return {}
            scenario_data = {}
            for raw_key, value in row_data.items():
                if raw_key == "outcome" and "ideal_outcome" in row_data:
                    continue
                col_name = canonical_scenario_column_name(str(raw_key))
                if col_name == "persona":
                    data_type = "persona"
                elif isinstance(value, (dict, list)):
                    data_type = "json"
                else:
                    data_type = "text"
                scenario_data[col_name] = {
                    "value": value,
                    "visible": True,
                    "dataset_column_id": None,
                    "column_name": col_name,
                    "data_type": data_type,
                }
            return scenario_data

        # Prefer the authoritative FK column over call_metadata: a rerun wipes
        # call_metadata (to drop the ALK batch claim), which used to blank these
        # columns for the reran row. obj.row_id survives the reset.
        if hasattr(obj, "row_id"):
            row_id = getattr(obj, "row_id", None) or call_metadata.get("row_id")
        elif isinstance(obj, dict):
            row_id = obj.get("row_id") or call_metadata.get("row_id")
        else:
            row_id = call_metadata.get("row_id")
        if row_id:
            row_id_str = str(row_id)

            # Use prefetched context if available (batch-loaded in view)
            ctx = self.context if hasattr(self, "context") and self.context else {}
            rows_map = ctx.get("rows_map")
            columns_by_dataset = ctx.get("columns_by_dataset")
            cells_by_row = ctx.get("cells_by_row")

            if rows_map is not None and row_id_str in rows_map:
                # Fast path: use prefetched data
                row = rows_map[row_id_str]
                ds_id = str(row.dataset.id) if row.dataset else None
                dataset_columns = columns_by_dataset.get(ds_id, []) if ds_id else []
                row_cells = cells_by_row.get(row_id_str, {})
            else:
                # Fallback: individual queries (for grouped results or missing
                # context). The row id can come from caller-written
                # call_metadata, so only live rows, columns and cells of the
                # call's own organization are read.
                organization_id = _execution_organization_id(obj)
                try:
                    row = org_rows(organization_id).get(id=row_id)
                except Row.DoesNotExist:
                    return {}
                dataset_columns = org_columns(organization_id).filter(
                    id__in=row.dataset.column_order
                )
                row_cells = None

            scenario_data = {}
            for dataset_column in dataset_columns:
                try:
                    if row_cells is not None:
                        # Use prefetched cells
                        cell = row_cells.get(str(dataset_column.id))
                    else:
                        # Fallback: individual query scoped to owning organization
                        cell = (
                            org_cells(_execution_organization_id(obj))
                            .filter(
                                column=dataset_column,
                                row_id=row.id,
                            )
                            .first()
                        )
                    cell_value = cell.value or "" if cell else ""
                except Exception:
                    cell_value = ""
                    traceback.print_exc()

                if dataset_column.name == "persona":
                    # Parse persona field if it's a string representation of a dict
                    persona_value = cell_value
                    if isinstance(persona_value, str):
                        try:
                            import ast

                            persona_data = ast.literal_eval(persona_value)
                        except (ValueError, SyntaxError):
                            persona_data = {}
                    elif isinstance(persona_value, dict):
                        persona_data = persona_value
                    else:
                        persona_data = {}
                    cell_value = persona_data

                canonical_name = canonical_scenario_column_name(dataset_column.name)
                scenario_data[canonical_name] = {
                    "value": cell_value,
                    "visible": True,
                    "dataset_column_id": str(dataset_column.id),
                    "dataset_id": str(row.dataset.id),
                    "column_name": canonical_name,
                    "data_type": dataset_column.data_type,
                }
        else:
            scenario_data = {}

        return scenario_data

    def _get_owned_scenario(self, obj):
        call_id = getattr(obj, "pk", None)
        if call_id is None:
            return None
        scenarios = self.context.get("owned_call_scenarios")
        if scenarios is not None:
            # A missing page-map entry is an authoritative negative result.
            return scenarios.get(str(call_id))

        request = self.context.get("request")
        caller_tenant = None
        workspace_id = getattr(getattr(request, "workspace", None), "pk", None)
        if request is not None and workspace_id is not None:
            organization = getattr(request, "organization", None) or getattr(
                getattr(request, "user", None), "organization", None
            )
            caller_tenant = (getattr(organization, "pk", None), workspace_id)
        # With no request workspace (an Admin or Owner reading across
        # workspaces), the view has already authorized the run, so the run's
        # own organization and workspace are the floor the scenario must meet.
        cache = self.__dict__.setdefault("_owned_scenario_cache", {}).setdefault(
            caller_tenant, {}
        )
        if str(call_id) not in cache:
            instances = (
                getattr(self.parent, "instance", None)
                if isinstance(self.parent, serializers.ListSerializer)
                else None
            )
            call_ids = (
                {getattr(item, "pk", None) for item in instances}
                if instances is not None
                else {call_id}
            )
            call_ids = (call_ids | {call_id}) - {None}
            projection = owned_call_scenario_map(call_ids, caller_tenant=caller_tenant)
            cache.update({str(pk): projection.get(str(pk)) for pk in call_ids})
        return cache[str(call_id)]

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_scenario(self, obj):
        scenario = self._get_owned_scenario(obj)
        return scenario["name"] if scenario is not None else None

    def get_scenario_id(self, obj):
        """Keep the existing string-id type without traversing the raw FK."""
        scenario = self._get_owned_scenario(obj)
        return scenario["id"] if scenario is not None else None

    def _get_active_scenario_graph(self, obj):
        scenario_id = getattr(obj, "scenario_id", None)
        if not scenario_id:
            return None

        ctx = self.context if hasattr(self, "context") and self.context else {}
        if "owned_scenario_graphs" in ctx and ctx["owned_scenario_graphs"] is not None:
            return ctx["owned_scenario_graphs"].get(str(scenario_id))
        if "scenario_graphs_by_scenario" in ctx:
            graphs_map = ctx["scenario_graphs_by_scenario"]
            if graphs_map is not None:
                return graphs_map.get(str(scenario_id))

        request = ctx.get("request")
        request_workspace_id = getattr(getattr(request, "workspace", None), "pk", None)
        if request is not None and request_workspace_id is not None:
            organization = getattr(request, "organization", None) or getattr(
                getattr(request, "user", None), "organization", None
            )
            organization_id = getattr(organization, "pk", None)
            workspace_id = request_workspace_id
        else:
            # No request workspace: the view authorized the run, whose own
            # tenant then scopes the graph.
            run_test = obj.test_execution.run_test
            organization_id = run_test.organization_id
            workspace_id = run_test.workspace_id
        key = (organization_id, workspace_id, scenario_id)
        cache = self.__dict__.setdefault("_owned_graph_cache", {})
        if key not in cache:
            cache[key] = (
                owned_scenario_graphs(
                    organization_id=organization_id, workspace_id=workspace_id
                )
                .filter(scenario_id=scenario_id, is_active=True)
                .order_by("-created_at")
                .first()
            )
        return cache[key]

    def get_scenario_graph(self, obj):
        graph = self._get_active_scenario_graph(obj)
        if not graph or not isinstance(graph.graph_config, dict):
            return {}
        return graph.graph_config.get("graph_data", {}) or {}

    def get_scenario_graph_id(self, obj):
        graph = self._get_active_scenario_graph(obj)
        return str(graph.id) if graph else None

    # def get_error_localizer_tasks(self, obj):
    #     """Get error localizer tasks for this call execution"""
    #     try:
    #         from model_hub.models.error_localizer_model import (
    #             ErrorLocalizerSource,
    #             ErrorLocalizerTask,
    #         )

    #         # Handle both model instances and dictionaries (from grouping)
    #         if hasattr(obj, "id"):
    #             obj_id = obj.id
    #         else:
    #             obj_id = obj.get("id") if isinstance(obj, dict) else None

    #         # For grouped results, return empty list as error localizer tasks are not available
    #         if isinstance(obj, dict) and "count" in obj:
    #             return []

    #         if not obj_id:
    #             return []

    #         # Find error localizer tasks for this call execution
    #         # The source_id format is "call_execution_id_eval_config_id"
    #         call_execution_tasks = ErrorLocalizerTask.objects.filter(
    #             source=ErrorLocalizerSource.SIMULATE.value, source_id=str(obj_id)
    #         )

    #         error_localizer_data = []
    #         for task in call_execution_tasks:
    #             # Extract eval_config_id from source_id

    #             eval_config_id = task.metadata.get("eval_config_id")

    #             error_localizer_data.append(
    #                 {
    #                     "taskId": str(task.id),
    #                     "evalConfigId": eval_config_id,
    #                     "status": task.status,
    #                     "evalResult": task.eval_result,
    #                     "evalExplanation": task.eval_explanation,
    #                     "inputData": task.input_data,
    #                     "inputKeys": task.input_keys,
    #                     "inputTypes": task.input_types,
    #                     "rulePrompt": task.rule_prompt,
    #                     "errorAnalysis": task.error_analysis,
    #                     "selectedInputKey": task.selected_input_key,
    #                     "errorMessage": task.error_message,
    #                     "createdAt": (
    #                         task.created_at.isoformat() if task.created_at else None
    #                     ),
    #                     "updatedAt": (
    #                         task.updated_at.isoformat() if task.updated_at else None
    #                     ),
    #                 }
    #             )

    #         return error_localizer_data
    #     except Exception as e:
    #         # Log error but don't fail the serializer
    #         import logging

    #         logger = logging.getLogger(__name__)
    #         logger.error(
    #             f"Error fetching error localizer tasks for call execution {obj_id}: {str(e)}"
    #         )
    #         return []

    def get_rerun_snapshots(self, obj):
        """Get rerun snapshots for this call execution - only call_and_eval type"""
        try:
            # Handle both model instances and dictionaries (from grouping)
            if hasattr(obj, "id"):
                obj_id = obj.id
            else:
                obj_id = obj.get("id") if isinstance(obj, dict) else None

            # For grouped results, return empty list
            if isinstance(obj, dict) and "count" in obj:
                return []

            if not obj_id:
                return []

            # Use prefetched context if available (batch-loaded in view)
            ctx = self.context if hasattr(self, "context") and self.context else {}
            snapshots_by_call = ctx.get("snapshots_by_call")

            if snapshots_by_call is not None:
                snapshots = snapshots_by_call.get(str(obj_id), [])
            else:
                # Fallback: individual query
                snapshots = CallExecutionSnapshot.objects.filter(
                    call_execution_id=obj_id,
                    rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                ).order_by("-snapshot_timestamp")

            # Serialize the snapshots, with this call's answer on recordings,
            # so no snapshot looks it up again.
            snapshot_serializer = CallExecutionSnapshotSerializer(
                snapshots,
                many=True,
                context={CALL_RECORDINGS_KEPT_CONTEXT_KEY: self._recordings_kept(obj)},
            )
            return snapshot_serializer.data

        except Exception as e:
            # Logged by its type only; the snapshots are left out rather than
            # failing the serializer.
            logger.error(
                "rerun_snapshots_unavailable",
                call_execution_id=str(getattr(obj, "id", "") or ""),
                error_type=type(e).__name__,
            )
            return []

    def get_is_snapshot(self, obj):
        """Check if this is a snapshot (when obj is a dict from flattened data)"""
        if isinstance(obj, dict):
            return obj.get("is_snapshot", False)
        return False

    def get_snapshot_timestamp(self, obj):
        """Get snapshot timestamp (when obj is a dict from flattened data)"""
        if isinstance(obj, dict):
            return obj.get("snapshot_timestamp")
        return None

    def get_rerun_type(self, obj):
        """Get rerun type (when obj is a dict from flattened data)"""
        if isinstance(obj, dict):
            return obj.get("rerun_type")
        return None

    def get_original_call_execution_id(self, obj):
        """Get original call execution ID (when obj is a dict from flattened data)"""
        if isinstance(obj, dict):
            return obj.get("original_call_execution_id")
        return None

    def get_overall_score(self, obj):
        """Get overall score, using CSAT score for chat agents if overall_score is null"""
        # Handle grouped/flattened data
        if isinstance(obj, dict):
            return obj.get("overall_score") or obj.get("avg_overall_score")

        # First check if overall_score is already set (should be CSAT for chat agents)
        if hasattr(obj, "overall_score") and obj.overall_score is not None:
            return obj.overall_score

        # For chat agents, fallback to CSAT score from conversation_metrics_data if overall_score is null
        if hasattr(obj, "test_execution") and obj.test_execution:
            agent_definition = obj.test_execution.run_test.agent_definition
            agent_type = agent_definition.agent_type if agent_definition else None
            if agent_type == "text":
                # For chat agents, check conversation_metrics_data for CSAT score
                if (
                    hasattr(obj, "conversation_metrics_data")
                    and obj.conversation_metrics_data
                ):
                    csat_score = obj.conversation_metrics_data.get("csat_score")
                    if csat_score is not None:
                        return float(csat_score)

        return None

    def get_total_tokens(self, obj):
        """Get total tokens from conversation_metrics_data"""
        if isinstance(obj, dict):
            # Handle grouped/flattened data
            return obj.get("total_tokens")
        if hasattr(obj, "conversation_metrics_data") and obj.conversation_metrics_data:
            return obj.conversation_metrics_data.get("total_tokens")
        return None

    def get_input_tokens(self, obj):
        """Get input tokens from conversation_metrics_data"""
        if isinstance(obj, dict):
            # Handle grouped/flattened data
            return obj.get("input_tokens")
        if hasattr(obj, "conversation_metrics_data") and obj.conversation_metrics_data:
            return obj.conversation_metrics_data.get("input_tokens")
        return None

    def get_output_tokens(self, obj):
        """Get output tokens from conversation_metrics_data"""
        if isinstance(obj, dict):
            # Handle grouped/flattened data
            return obj.get("output_tokens")
        if hasattr(obj, "conversation_metrics_data") and obj.conversation_metrics_data:
            return obj.conversation_metrics_data.get("output_tokens")
        return None

    def get_avg_latency_ms(self, obj):
        """Get average latency from conversation_metrics_data"""
        if isinstance(obj, dict):
            # Handle grouped/flattened data
            return obj.get("avg_latency_ms")
        if hasattr(obj, "conversation_metrics_data") and obj.conversation_metrics_data:
            return obj.conversation_metrics_data.get("avg_latency_ms")
        return None

    def get_turn_count(self, obj):
        """Get turn count from conversation_metrics_data"""
        if isinstance(obj, dict):
            # Handle grouped/flattened data
            return obj.get("turn_count")
        if hasattr(obj, "conversation_metrics_data") and obj.conversation_metrics_data:
            turn_count = obj.conversation_metrics_data.get("turn_count")
            if turn_count is not None:
                return turn_count

            # Voice parity with chat semantics: use agent (bot) turns.
            bot_message_count = obj.conversation_metrics_data.get("bot_message_count")
            if bot_message_count is not None:
                return bot_message_count

            # Voice conversations currently store message counts in detailed_data.
            # Legacy fallback when agent-only counts are unavailable.
            message_count = obj.conversation_metrics_data.get("message_count")
            if message_count is not None:
                return message_count

            user_message_count = obj.conversation_metrics_data.get("user_message_count")
            bot_message_count = obj.conversation_metrics_data.get("bot_message_count")
            if user_message_count is not None or bot_message_count is not None:
                return (user_message_count or 0) + (bot_message_count or 0)
        return None

    def get_agent_talk_percentage(self, obj):
        if isinstance(obj, dict):
            return obj.get("agent_talk_percentage")
        talk_ratio = getattr(obj, "talk_ratio", None)
        if talk_ratio is not None and talk_ratio >= 0:
            denominator = talk_ratio + 1
            if denominator > 0:
                return round((talk_ratio / denominator) * 100, 1)
        return None

    def get_csat_score(self, obj):
        """Get CSAT score from conversation_metrics_data"""
        if isinstance(obj, dict):
            # Handle grouped/flattened data
            return obj.get("csat_score")
        if hasattr(obj, "conversation_metrics_data") and obj.conversation_metrics_data:
            return obj.conversation_metrics_data.get("csat_score")
        return None

    def _get_processing_skip(self, obj):
        if isinstance(obj, dict):
            call_metadata = obj.get("call_metadata")
        else:
            call_metadata = getattr(obj, "call_metadata", None)
        if not isinstance(call_metadata, dict):
            return False, None

        skipped = bool(call_metadata.get("processing_skipped", False))
        reason = call_metadata.get("processing_skip_reason")
        return skipped, reason

    def get_processing_skipped(self, obj):
        skipped, _ = self._get_processing_skip(obj)
        return skipped

    def get_processing_skip_reason(self, obj):
        _, reason = self._get_processing_skip(obj)
        return reason

    def _call_metadata_dict(self, obj) -> dict:
        if isinstance(obj, dict):
            meta = obj.get("call_metadata")
        else:
            meta = getattr(obj, "call_metadata", None)
        return meta if isinstance(meta, dict) else {}

    def _metadata_ms(self, obj, key: str) -> int | None:
        value = self._call_metadata_dict(obj).get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(round(value))

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_ttfw_ms(self, obj):
        return self._metadata_ms(obj, "ttfw_ms")

    @swagger_serializer_method(
        serializer_or_field=serializers.IntegerField(allow_null=True)
    )
    def get_media_connected_offset_ms(self, obj):
        return self._metadata_ms(obj, "media_connected_offset_ms")

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(allow_null=True)
    )
    def get_provider_end_reason(self, obj):
        value = self._call_metadata_dict(obj).get("provider_end_reason")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None


class TestExecutionDetailResponseSerializer(serializers.Serializer):
    """Paginated response for GET /simulate/test-executions/{id}/."""

    count = serializers.IntegerField(read_only=True)
    next = serializers.CharField(read_only=True, allow_null=True)
    previous = serializers.CharField(read_only=True, allow_null=True)
    results = serializers.ListField(
        child=serializers.DictField(),
        read_only=True,
        help_text="Call execution rows may include dynamic eval/scenario columns.",
    )
    total_pages = serializers.IntegerField(read_only=True)
    current_page = serializers.IntegerField(read_only=True)
    column_order = serializers.ListField(child=serializers.DictField(), read_only=True)
    error_messages = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    status = serializers.CharField(read_only=True, required=False)
    provider = serializers.CharField(read_only=True, required=False)
    agent_type = serializers.CharField(read_only=True, required=False)


class RunTestKPIsResponseSerializer(serializers.Serializer):
    """Response for GET /simulate/test-executions/{id}/kpis/."""

    total_calls = serializers.IntegerField(read_only=True)
    # The run's COMPLETED-status call count, for both modalities. Distinct
    # from `total_calls` (every status), `connected_calls`
    # (`connected_voice_calls` on a voice run), and from
    # `TestExecution.completed_calls`, an unrelated counter column of the
    # same name.
    completed_calls = serializers.IntegerField(
        read_only=True,
        help_text="Number of non-deleted calls with status completed.",
    )
    scenario_count = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Distinct scenarios a hosted environment's run covered (its calls' case keys). "
            "Null for a native run, whose scenarios are the run's own."
        ),
    )
    started_at = serializers.DateTimeField(
        read_only=True,
        help_text="When this run started (not when its run test was made).",
    )
    avg_score = serializers.FloatField(read_only=True)
    avg_response = serializers.FloatField(read_only=True)
    calls_attempted = serializers.IntegerField(read_only=True)
    connected_calls = serializers.IntegerField(read_only=True)
    calls_connected_percentage = serializers.FloatField(read_only=True)
    scenario_graphs = serializers.DictField(
        child=serializers.DictField(child=serializers.JSONField()), read_only=True
    )
    agent_type = serializers.CharField(read_only=True)
    is_inbound = serializers.BooleanField(read_only=True, allow_null=True)
    avg_agent_latency = serializers.FloatField(read_only=True)
    avg_user_interruption_count = serializers.FloatField(read_only=True)
    avg_user_interruption_rate = serializers.FloatField(read_only=True)
    avg_user_wpm = serializers.FloatField(read_only=True)
    avg_bot_wpm = serializers.FloatField(read_only=True)
    avg_talk_ratio = serializers.FloatField(read_only=True)
    avg_ai_interruption_count = serializers.FloatField(read_only=True)
    avg_ai_interruption_rate = serializers.FloatField(read_only=True)
    avg_stop_time_after_interruption = serializers.FloatField(read_only=True)
    agent_talk_percentage = serializers.FloatField(read_only=True)
    customer_talk_percentage = serializers.FloatField(read_only=True)
    avg_total_tokens = serializers.FloatField(read_only=True)
    avg_input_tokens = serializers.FloatField(read_only=True)
    avg_output_tokens = serializers.FloatField(read_only=True)
    avg_chat_latency_ms = serializers.FloatField(read_only=True)
    avg_turn_count = serializers.FloatField(read_only=True)
    avg_csat_score = serializers.FloatField(read_only=True)
    failed_calls = serializers.IntegerField(read_only=True)
    debug_failures_connected_calls = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Connected calls as Debug failures counts them: per call and live "
            "calls only. Null until the run finishes. Unlike connected_calls, it "
            "counts a completed chat on a voice run and skips a deleted call."
        ),
    )
    failing_calls = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Calls whose outcome is failed or error, excluding hosted harness errors "
            "not attributed to the agent. Null until the run finishes. Unlike "
            "failed_calls, it counts a completed call that failed its evals."
        ),
    )
    has_debug_failures_analysis = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Whether the run has a Debug failures analysis the optimiser-analysis "
            "read returns, in any status. Null until the run finishes."
        ),
    )
    total_duration = serializers.FloatField(read_only=True)


class EvalExplanationClusterSerializer(serializers.Serializer):
    kind = serializers.CharField(read_only=True, required=False)
    confidence = serializers.CharField(read_only=True, required=False)
    theme = serializers.CharField(read_only=True, required=False)
    guidance = serializers.CharField(read_only=True, required=False)
    evidenceSummary = serializers.CharField(read_only=True, required=False)
    eval_config_id = serializers.UUIDField(read_only=True, required=False)
    eval_template_id = serializers.UUIDField(read_only=True, required=False)
    eval_name = serializers.CharField(read_only=True, required=False)


class EvalExplanationSummaryResultSerializer(serializers.Serializer):
    response = serializers.DictField(
        child=serializers.ListField(child=EvalExplanationClusterSerializer()),
        allow_null=True,
    )
    last_updated = serializers.DateTimeField(allow_null=True)
    status = serializers.CharField()


class EvalExplanationSummaryResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalExplanationSummaryResultSerializer()


class EvalExplanationSummaryRefreshResultSerializer(serializers.Serializer):
    message = serializers.CharField()


class EvalExplanationSummaryRefreshResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = EvalExplanationSummaryRefreshResultSerializer()


class OptimiserAnalysisResultPayloadSerializer(serializers.Serializer):
    response = serializers.DictField(child=serializers.JSONField(), allow_null=True)
    status = serializers.CharField()
    last_updated = serializers.DateTimeField(required=False)
    message = serializers.CharField(required=False, allow_blank=True)


class OptimiserAnalysisResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = OptimiserAnalysisResultPayloadSerializer()


class OptimiserAnalysisRefreshResultSerializer(serializers.Serializer):
    message = serializers.CharField()
    status = serializers.CharField()


class OptimiserAnalysisRefreshResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = OptimiserAnalysisRefreshResultSerializer()


class CallExecutionSerializer(_PublicCallDataSerializer):
    """Serializer for CallExecution model"""

    transcripts = serializers.SerializerMethodField()
    scenario_name = serializers.CharField(source="scenario.name", read_only=True)
    response_time_seconds = serializers.SerializerMethodField()
    system_metrics = serializers.SerializerMethodField()
    cost_breakdown = serializers.SerializerMethodField()
    error_localizer_tasks = serializers.SerializerMethodField()
    processing_skipped = serializers.SerializerMethodField()
    processing_skip_reason = serializers.SerializerMethodField()
    # Return customer_call_id as service_provider_call_id for frontend compatibility
    service_provider_call_id = serializers.CharField(
        source="customer_call_id", read_only=True
    )

    class Meta:
        model = CallExecution
        fields = [
            "id",
            "phone_number",
            "service_provider_call_id",
            "status",
            "started_at",
            "completed_at",
            "duration_seconds",
            "recording_url",
            "cost_cents",
            "call_metadata",
            "error_message",
            "scenario_name",
            "transcripts",
            "created_at",
            "updated_at",
            # Provider payload
            "provider_call_data",
            "stereo_recording_url",
            "ended_reason",
            "stt_cost_cents",
            "llm_cost_cents",
            "tts_cost_cents",
            "overall_score",
            "response_time_ms",
            "response_time_seconds",
            "assistant_id",
            "customer_number",
            "call_type",
            "ended_at",
            "analysis_data",
            "evaluation_data",
            "message_count",
            "transcript_available",
            "recording_available",
            "eval_outputs",
            "error_localizer_tasks",
            "call_summary",
            "agent_version",
            "customer_cost_cents",
            "system_metrics",
            "cost_breakdown",
            "customer_call_id",
            "simulation_call_type",
            "processing_skipped",
            "processing_skip_reason",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "call_metadata" in data:
            # Where the end reason came from, and secrets, are not sent; every
            # other key is sent as stored.
            data["call_metadata"] = call_metadata_for_answer(data["call_metadata"])
        # Where the call's run is not known to keep recordings, its recording
        # fields read empty, its provider data and metadata hold no URL, and
        # its error-localizer tasks are served without their sources. Only
        # the response is changed; the call itself is left as it is.
        if not _recordings_kept_in_context(self, instance):
            withhold_call_recordings(data)
            for field in _CALL_URL_FIELDS:
                if field in data:
                    data[field] = without_urls(data[field])
            if "error_localizer_tasks" in data:
                data["error_localizer_tasks"] = _withheld_error_localizer_tasks(
                    data["error_localizer_tasks"]
                )
        return data

    def get_transcripts(self, obj):
        """Get transcripts excluding those with 'unknown' role"""
        # Filter out transcripts with 'unknown' speaker role
        prefetched_transcripts = getattr(obj, "__dict__", {}).get("visible_transcripts")
        if prefetched_transcripts is not None:
            filtered_transcripts = prefetched_transcripts
        elif hasattr(obj, "transcripts"):
            filtered_transcripts = with_speakers(
                obj.transcripts.exclude(speaker_role=CallTranscript.SpeakerRole.UNKNOWN)
            )
        else:
            return []

        call_metadata = getattr(obj, "call_metadata", None) or {}
        offset = call_metadata.get("recording_offset_ms", 0)
        from simulate.utils.speaker_roles import SpeakerRoleResolver

        rows = CallTranscriptSerializer(
            filtered_transcripts,
            many=True,
            context={"recording_offset_ms": offset},
        ).data
        # Pending calls commonly have neither transcripts nor provider data.
        # Resolve only when there are roles to align; nonempty transcripts
        # still diagnose missing/unsupported provider metadata.
        if not rows:
            return []
        return SpeakerRoleResolver.align_transcript_rows(
            rows,
            provider=SpeakerRoleResolver.detect_provider(
                getattr(obj, "provider_call_data", None),
                call_metadata=call_metadata,
            ),
            is_outbound=SpeakerRoleResolver.detect_is_outbound(obj),
        )

    def get_response_time_seconds(self, obj):
        """Convert response_time_ms to seconds"""
        # Handle both model instances and dictionaries (from grouping)
        if hasattr(obj, "response_time_ms"):
            response_time_ms = obj.response_time_ms
        else:
            response_time_ms = (
                obj.get("response_time_ms") if isinstance(obj, dict) else None
            )

        if response_time_ms is not None:
            return round(response_time_ms / 1000, 3)
        return None

    @swagger_serializer_method(
        serializer_or_field=CallExecutionErrorLocalizerTaskSerializer(many=True)
    )
    def get_error_localizer_tasks(self, obj):
        """Get error localizer tasks for this call execution."""
        from model_hub.selectors.error_localizer import (
            list_error_localizer_tasks_for_call_execution,
            serialize_error_localizer_task,
        )

        obj_id = None
        try:
            # Handle both model instances and dictionaries (from grouping)
            if hasattr(obj, "id"):
                obj_id = obj.id
            else:
                obj_id = obj.get("id") if isinstance(obj, dict) else None

            if not obj_id:
                return []

            ctx = self.context if hasattr(self, "context") and self.context else {}
            tasks_by_call = ctx.get("error_localizer_tasks_by_call")
            if tasks_by_call is not None:
                tasks = tasks_by_call.get(str(obj_id), [])
            else:
                request = ctx.get("request")
                workspace = getattr(request, "workspace", None) if request else None
                tasks = list_error_localizer_tasks_for_call_execution(
                    obj_id, workspace=workspace
                )
            return [serialize_error_localizer_task(task) for task in tasks]
        except Exception as e:
            # Log the error type only, and don't fail the serializer.
            logger.error(
                "error_localizer_tasks_unavailable",
                call_execution_id=str(obj_id) if obj_id else None,
                error_type=type(e).__name__,
            )
            return []

    def get_system_metrics(self, obj):
        metrics = getattr(obj, "customer_latency_metrics", None)
        if not isinstance(metrics, dict):
            return None

        # Support both payload shapes:
        # 1) {"systemMetrics": {...}, "turnLatencies": [...]}
        # 2) legacy flat {"endpointing": ..., "model": ...}
        system_metrics = metrics.get("systemMetrics")
        if isinstance(system_metrics, dict):
            return system_metrics

        if any(
            key in metrics
            for key in (
                "endpointing",
                "transcriber",
                "model",
                "voice",
                "turn",
                "avg_agent_latency_ms",
            )
        ):
            return metrics

        return None

    def get_simulation_call_type(self, obj):
        simulation_call_type = getattr(obj, "simulation_call_type", None)
        if simulation_call_type:
            return simulation_call_type
        return CallExecution.SimulationCallType.VOICE

    def get_cost_breakdown(self, obj):
        breakdown = getattr(obj, "customer_cost_breakdown", None)
        if isinstance(breakdown, dict):
            return breakdown
        return None

    def _get_processing_skip(self, obj):
        call_metadata = getattr(obj, "call_metadata", None)
        if not isinstance(call_metadata, dict):
            return False, None

        skipped = bool(call_metadata.get("processing_skipped", False))
        reason = call_metadata.get("processing_skip_reason")
        return skipped, reason

    def get_processing_skipped(self, obj):
        skipped, _ = self._get_processing_skip(obj)
        return skipped

    def get_processing_skip_reason(self, obj):
        _, reason = self._get_processing_skip(obj)
        return reason


class TestExecutionSerializer(serializers.ModelSerializer):
    """Serializer for TestExecution model"""

    calls = CallExecutionSerializer(many=True, read_only=True)
    run_test_name = serializers.CharField(source="run_test.name", read_only=True)
    agent_definition_name = serializers.CharField(
        source="run_test.agent_definition.agent_name", read_only=True
    )

    # New fields for simulator and agent definition used in this execution
    simulator_agent_name = serializers.CharField(
        source="simulator_agent.name", read_only=True
    )
    simulator_agent_id = serializers.UUIDField(
        source="simulator_agent.id", read_only=True
    )
    agent_definition_used_name = serializers.CharField(
        source="agent_definition.agent_name", read_only=True
    )
    agent_definition_used_id = serializers.UUIDField(
        source="agent_definition.id", read_only=True
    )

    # Call metrics fields per test execution
    calls_attempted = serializers.SerializerMethodField()
    calls_connected_percentage = serializers.SerializerMethodField()

    class Meta:
        model = TestExecution
        fields = [
            "id",
            "run_test",
            "run_test_name",
            "agent_definition_name",
            "status",
            "error_reason",
            "started_at",
            "completed_at",
            "total_scenarios",
            "total_calls",
            "completed_calls",
            "failed_calls",
            "execution_metadata",
            "duration_seconds",
            "success_rate",
            "calls",
            "created_at",
            "scenario_ids",
            "simulator_agent_name",
            "simulator_agent_id",
            "agent_definition_used_name",
            "agent_definition_used_id",
            "calls_attempted",
            "calls_connected_percentage",
        ]
        read_only_fields = ["id", "created_at"]

    def get_calls_attempted(self, obj):
        """Count calls that are not pending or queued for this test execution."""
        if hasattr(obj, "_calls_total"):
            return obj._calls_total - obj._calls_pending - obj._calls_queued
        if "calls" in getattr(obj, "_prefetched_objects_cache", {}):
            calls = obj.calls.all()
            total_calls = len(calls)
            pending_calls = sum(
                1 for call in calls if call.status == CallExecution.CallStatus.PENDING
            )
            queued_calls = sum(
                1
                for call in calls
                if call.status == CallExecution.CallStatus.REGISTERED
            )
            return total_calls - pending_calls - queued_calls

        # Single query to get total and excluded calls
        call_counts = obj.calls.aggregate(
            total_calls=Count("id"),
            pending_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.PENDING)
            ),
            queued_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.REGISTERED)
            ),
        )

        # Calls attempted = total calls - pending calls - queued calls
        return (
            call_counts["total_calls"]
            - call_counts["pending_calls"]
            - call_counts["queued_calls"]
        )

    def get_calls_connected_percentage(self, obj):
        """Calculate percentage of calls connected (duration > 0 seconds) for this test execution."""
        if hasattr(obj, "_calls_total") and hasattr(obj, "_calls_connected"):
            calls_attempted = obj._calls_total - obj._calls_pending - obj._calls_queued
            if calls_attempted == 0:
                return 0.0
            return round((obj._calls_connected / calls_attempted) * 100, 2)
        if "calls" in getattr(obj, "_prefetched_objects_cache", {}):
            calls = obj.calls.all()
            total_calls = len(calls)
            pending_calls = sum(
                1 for call in calls if call.status == CallExecution.CallStatus.PENDING
            )
            queued_calls = sum(
                1
                for call in calls
                if call.status == CallExecution.CallStatus.REGISTERED
            )
            connected_calls = sum(
                1
                for call in calls
                if call.duration_seconds is not None and call.duration_seconds > 0
            )
            calls_attempted = total_calls - pending_calls - queued_calls
            if calls_attempted == 0:
                return 0.0
            percentage = (connected_calls / calls_attempted) * 100
            return round(percentage, 2)

        # Single query to get all needed counts
        call_counts = obj.calls.aggregate(
            total_calls=Count("id"),
            pending_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.PENDING)
            ),
            queued_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.REGISTERED)
            ),
            connected_calls=Count("id", filter=Q(duration_seconds__gt=0)),
        )

        calls_attempted = (
            call_counts["total_calls"]
            - call_counts["pending_calls"]
            - call_counts["queued_calls"]
        )

        if calls_attempted == 0:
            return 0.0

        # Calculate percentage
        percentage = (call_counts["connected_calls"] / calls_attempted) * 100
        return round(percentage, 2)


class DebugAnalysisEvidenceSerializer(serializers.Serializer):
    evidence_id = serializers.CharField()
    call_execution_id = serializers.UUIDField(allow_null=True)
    excerpt = serializers.CharField()


class DebugAnalysisClusterSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    cluster_id = serializers.CharField()
    title = serializers.CharField(allow_null=True)
    error_type = serializers.CharField()


class DebugAnalysisFindingSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.CharField(allow_null=True)
    statement = serializers.CharField()
    recovery = serializers.CharField(allow_null=True)
    category = serializers.CharField(allow_null=True)
    group_label = serializers.CharField(allow_null=True)
    fix_layer = serializers.CharField(allow_null=True)
    confidence = serializers.CharField(allow_null=True)
    # The authored sub-goal this finding breaks, when it breaks one.
    goal = serializers.CharField(allow_null=True)
    cluster = DebugAnalysisClusterSerializer(allow_null=True)
    evidence = DebugAnalysisEvidenceSerializer(many=True)


class DebugAnalysisCoverageSerializer(serializers.Serializer):
    scope = serializers.CharField()
    observed_call_count = serializers.IntegerField()
    read_complete = serializers.BooleanField()


class DebugAnalysisReportSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    execution_status = serializers.CharField()
    outcome = serializers.CharField()
    coverage = DebugAnalysisCoverageSerializer()
    error_message = serializers.CharField(allow_null=True)
    grouping_status = serializers.CharField()
    recorded_at = serializers.DateTimeField()


class DebugAnalysisWaySerializer(serializers.Serializer):
    """One way a goal broke (a grouping cluster), or one one-off agent issue."""

    id = serializers.CharField()
    title = serializers.CharField()
    phrase = serializers.CharField()
    call_ids = serializers.ListField(child=serializers.UUIDField())


class DebugAnalysisGoalSerializer(serializers.Serializer):
    """A goal the run's evals say broke, and how it broke."""

    goal = serializers.CharField()
    label = serializers.CharField()
    criteria = serializers.CharField(allow_null=True)
    broken_call_ids = serializers.ListField(child=serializers.UUIDField())
    tested_call_count = serializers.IntegerField()
    ways = DebugAnalysisWaySerializer(many=True)
    unexplained_call_ids = serializers.ListField(child=serializers.UUIDField())


class DebugAnalysisSummarySerializer(serializers.Serializer):
    measured_call_count = serializers.IntegerField()
    broken_goal_count = serializers.IntegerField()
    broken_call_count = serializers.IntegerField()
    one_off_count = serializers.IntegerField()
    # Calls our own test caller or platform broke; never counted against the agent.
    excluded_call_ids = serializers.ListField(child=serializers.UUIDField())
    # Calls whose own analysis failed: unread, not issue-free.
    unanalyzed_call_ids = serializers.ListField(child=serializers.UUIDField())


class DebugAnalysisCostSerializer(serializers.Serializer):
    """Read-only credit preview or settled spend for Debug failures."""

    status = serializers.ChoiceField(choices=("estimated", "actual", "unavailable"))
    credits = serializers.FloatField(allow_null=True)
    credits_max = serializers.FloatField(allow_null=True)
    calls_count = serializers.IntegerField(min_value=0)
    already_run = serializers.BooleanField()


class DebugAnalysisScoringWarningSerializer(serializers.Serializer):
    """Heuristic notice when Omega flags unrecovered issues on calls whose
    checks passed while tool-call checks are turned off."""

    kind = serializers.ChoiceField(choices=("tool_evaluation_disabled",))
    affected_call_ids = serializers.ListField(child=serializers.UUIDField())
    affected_call_count = serializers.IntegerField(min_value=1)
    affected_goals = serializers.ListField(child=serializers.CharField())
    message = serializers.CharField()
    estimated_regrade_credits = serializers.FloatField(allow_null=True)
    regrade_call_count = serializers.IntegerField(min_value=0)


class TestExecutionDebugAnalysisResponseSerializer(serializers.Serializer):
    test_execution_id = serializers.UUIDField()
    status = serializers.ChoiceField(
        choices=("not_requested", "pending", "running", "completed", "failed")
    )
    generation = serializers.IntegerField(allow_null=True)
    job_id = serializers.UUIDField(allow_null=True)
    error_message = serializers.CharField(allow_null=True)
    report = DebugAnalysisReportSerializer(allow_null=True)
    findings = DebugAnalysisFindingSerializer(many=True)
    cost = DebugAnalysisCostSerializer()
    summary = DebugAnalysisSummarySerializer(allow_null=True)
    goals = DebugAnalysisGoalSerializer(many=True)
    one_offs = DebugAnalysisWaySerializer(many=True)
    # Unrecovered issues Omega saw on goals the run's evals passed. Never counted
    # as broken goals or one-offs; the eval still decides what broke.
    eval_disagreements = DebugAnalysisWaySerializer(many=True)
    scoring_warning = DebugAnalysisScoringWarningSerializer(allow_null=True)


class TestExecutionDebugAnalysisErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    detail = serializers.CharField()


class TestExecutionDebugAnalysisNotFoundSerializer(serializers.Serializer):
    detail = serializers.CharField()


class TestExecutionStatusSerializer(serializers.Serializer):
    """Serializer for test execution status response"""

    run_test_id = serializers.CharField()
    execution_id = serializers.CharField()
    status = serializers.CharField()
    total_scenarios = serializers.IntegerField()
    total_calls = serializers.IntegerField()
    completed_calls = serializers.IntegerField()
    failed_calls = serializers.IntegerField()
    success_rate = serializers.FloatField()
    start_time = serializers.DateTimeField()
    end_time = serializers.DateTimeField(allow_null=True)
    scenarios = serializers.ListField(child=serializers.DictField())
    error = serializers.CharField(allow_null=True)


class TestExecutionRequestSerializer(serializers.Serializer):
    """Serializer for test execution request"""

    run_test_id = serializers.CharField()
    scenario_ids = serializers.ListField(child=serializers.CharField(), required=False)
    execution_metadata = serializers.JSONField(required=False)


class AllActiveTestsSerializer(serializers.Serializer):
    """Serializer for all active tests response"""

    active_tests = serializers.DictField()
    total_active = serializers.IntegerField()


class ColumnOrderSerializer(serializers.Serializer):
    """Serializer for column order management"""

    column_name = serializers.CharField()
    id = serializers.CharField()
    visible = serializers.BooleanField()


class TestExecutionColumnOrderSerializer(serializers.Serializer):
    """Serializer for updating column order in test execution"""

    column_order = ColumnOrderSerializer(many=True)


class TestExecutionColumnOrderResponseSerializer(serializers.Serializer):
    """Response serializer for persisted test-execution column order."""

    message = serializers.CharField(read_only=True)
    column_order = ColumnOrderSerializer(many=True, read_only=True)


class PerformanceSummarySerializer(serializers.Serializer):
    """Serializer for Performance Summary data"""

    test_run_performance_metrics = serializers.DictField(
        child=serializers.FloatField(),
        help_text="Performance metrics including pass rate, total test runs, and latest fail rate",
    )

    top_performing_scenarios = serializers.ListField(
        child=serializers.DictField(
            child=serializers.CharField(),
            help_text="List of top performing scenarios with their performance scores",
        ),
        help_text="List of top performing scenarios",
    )


class TestExecutionAnalyticsSerializer(serializers.Serializer):
    """Serializer for Test Execution Analytics data"""

    fail_rate_over_test_runs = serializers.DictField(
        help_text="Fail rate data for scatter plot chart"
    )

    evaluation_categories_over_test_runs = serializers.DictField(
        help_text="Evaluation categories data for line graph chart"
    )

    metadata = serializers.DictField(help_text="Metadata about the analytics data")


class RunTestAnalyticsSerializer(serializers.Serializer):
    """Serializer for run-test analytics across multiple test executions."""

    run_test_info = serializers.DictField(help_text="Run test metadata")
    fail_rate_trends = serializers.ListField(
        child=serializers.DictField(), help_text="Fail-rate trend points"
    )
    evaluation_score_trends = serializers.ListField(
        child=serializers.DictField(), help_text="Evaluation score trend points"
    )
    performance_comparison = serializers.ListField(
        child=serializers.DictField(), help_text="Per-execution performance rows"
    )
    summary_stats = serializers.DictField(
        required=False, help_text="Aggregate performance summary"
    )


class TestExecutionRerunSerializer(serializers.Serializer):
    """Serializer for bulk test execution rerun requests"""

    rerun_type = serializers.ChoiceField(
        choices=[
            ("eval_only", "Evaluation Only"),
            ("call_and_eval", "Call and Evaluation"),
        ],
        help_text="Type of rerun: evaluation only or call plus evaluation",
    )

    test_execution_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="List of specific test execution IDs to rerun",
    )

    select_all = serializers.BooleanField(
        default=False,
        help_text="Whether to rerun all test executions in the run test",
    )

    def validate(self, data):
        """Validate that either test_execution_ids or select_all is provided"""
        if not data.get("select_all") and not data.get("test_execution_ids"):
            raise serializers.ValidationError(
                "Either 'select_all' must be True or 'test_execution_ids' must be provided"
            )
        return data


class TestExecutionBulkDeleteSerializer(serializers.Serializer):
    """Serializer for bulk test execution delete requests"""

    test_execution_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="List of specific test execution IDs to delete",
    )

    select_all = serializers.BooleanField(
        default=False,
        help_text="Whether to delete all test executions in the run test",
    )

    def validate(self, data):
        """Validate that either test_execution_ids or select_all is provided"""
        if not data.get("select_all") and not data.get("test_execution_ids"):
            raise serializers.ValidationError(
                "Either 'select_all' must be True or 'test_execution_ids' must be provided"
            )
        return data


class TestExecutionBulkDeleteResponseSerializer(serializers.Serializer):
    """Response serializer for bulk deleting test executions from a run test."""

    message = serializers.CharField(read_only=True)
    run_test_id = serializers.UUIDField(read_only=True)
    deleted_count = serializers.IntegerField(read_only=True)
    deleted_ids = serializers.ListField(child=serializers.UUIDField(), read_only=True)


class TestExecutionRerunResultSerializer(serializers.Serializer):
    """Per-test-execution result in the bulk rerun response."""

    test_execution_id = serializers.UUIDField(read_only=True)
    success_count = serializers.IntegerField(read_only=True)
    failure_count = serializers.IntegerField(read_only=True)
    successful_reruns = serializers.ListField(
        child=serializers.UUIDField(), read_only=True
    )
    failed_reruns = serializers.ListField(child=serializers.DictField(), read_only=True)
    dispatch_error = serializers.CharField(
        required=False, allow_null=True, read_only=True
    )
    skipped = serializers.BooleanField(required=False, read_only=True)
    reason = serializers.CharField(required=False, read_only=True)


class TestExecutionRerunResponseSerializer(serializers.Serializer):
    """Response serializer for bulk rerun of test executions."""

    message = serializers.CharField(read_only=True)
    run_test_id = serializers.UUIDField(read_only=True)
    rerun_type = serializers.CharField(read_only=True)
    total_test_executions = serializers.IntegerField(read_only=True)
    results = TestExecutionRerunResultSerializer(many=True, read_only=True)
    overall_success_count = serializers.IntegerField(read_only=True)
    overall_failure_count = serializers.IntegerField(read_only=True)


# Migrated to simulate/serializers/requests/run_test_evals.py
# Re-exported here for backward compatibility.
from simulate.serializers.requests.run_test_evals import (  # noqa: E402
    RunNewEvalsOnTestExecutionSerializer,
)

__all__ = ["RunNewEvalsOnTestExecutionSerializer"]
