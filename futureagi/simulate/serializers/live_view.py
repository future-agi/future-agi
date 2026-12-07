"""Frozen request, response, WebSocket, and ALK v1.4 event serializers for Simulation Live View."""

from __future__ import annotations

from copy import copy

from drf_yasg import openapi
from drf_yasg.inspectors import NotHandled, ReferencingSerializerInspector
from rest_framework import serializers

from simulate.constants.live_view import (
    MAX_LIVE_VIEW_TRIALS,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveEpochStep,
    LiveListenMode,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveToolCallStatus,
    LiveTrialEvalKind,
    LiveTrialState,
    LiveTrialSubGoalResult,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
    LiveWsFrameType,
    RunCostNotInTotalStatus,
    RunCostState,
    RunGroupMemberStatus,
    RunSubmitOutcomeCode,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.serializers.harness_job import (
    HarnessRunCreateResponseSerializer,
    RunSeedField,
    RunStopSerializer,
)
from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
from simulate.serializers.run_resume import RunResumeSerializer
from simulate.services.scoring_status import EVAL_STATUSES
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import JsonValueField


class NullableLiveViewRefInspector(ReferencingSerializerInspector):
    """Preserve nullability on nullable nested Live View serializers in Swagger 2."""

    def field_to_swagger_object(
        self, field, swagger_object_type, use_references, **kwargs
    ):
        if not (
            use_references
            and swagger_object_type is openapi.Schema
            and isinstance(field, serializers.Serializer)
            and field.allow_null
            and type(field.parent).__module__ == __name__
            and self.get_serializer_ref_name(field)
        ):
            return NotHandled
        non_null = copy(field)
        non_null.allow_null = False
        ref = super().field_to_swagger_object(
            non_null, swagger_object_type, use_references, **kwargs
        )
        return {"allOf": [ref], "x-nullable": True}


# --- ALK v1.4 outbound event payload serializers --------------------------------------


class AlkHeartbeatPayloadSerializer(serializers.Serializer):
    """Periodic guest liveness payload emitted every 5 seconds while a job runs."""

    active = serializers.ListField(
        child=serializers.CharField(min_length=1, max_length=255),
        max_length=5000,
        help_text="Execution scenario_key values currently active in the guest.",
    )
    queued = serializers.IntegerField(
        min_value=0,
        help_text="Number of trials still queued locally in the guest.",
    )


class LiveTurnToolCallSerializer(serializers.Serializer):
    """Inline tool call recorded within a live scenario turn."""

    id = serializers.CharField(
        min_length=1,
        max_length=128,
        help_text="Stable identifier for this tool invocation within the trial.",
    )
    name = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Name of the tool invoked by the agent or worker.",
    )
    status = serializers.ChoiceField(
        choices=LiveToolCallStatus.choices,
        help_text="Execution status of the tool call: pending, ok, or error.",
    )
    latency_ms = serializers.IntegerField(
        min_value=0,
        allow_null=True,
        help_text="Measured tool execution latency in milliseconds, or null while pending.",
    )
    args_preview = serializers.CharField(
        allow_blank=True,
        max_length=500,
        help_text="Redacted preview of the tool call arguments, capped at 500 characters.",
    )
    result_preview = serializers.CharField(
        allow_blank=True,
        max_length=500,
        help_text="Redacted preview of the tool call result, capped at 500 characters.",
    )


class LiveTurnHandoffSerializer(serializers.Serializer):
    """Multi-agent participant handoff emitted on a turn."""

    to = serializers.CharField(
        min_length=1,
        max_length=120,
        help_text="Identifier or label of the participant receiving control.",
    )

    def get_fields(self):
        fields = super().get_fields()
        return {
            "from": serializers.CharField(
                min_length=1,
                max_length=120,
                help_text="Identifier or label of the participant handing off control.",
            ),
            **fields,
        }


class LiveScenarioTurnSerializer(serializers.Serializer):
    """Single live turn payload shared by ALK scenario_turn events and trial evidence."""

    scenario_key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Trial execution_key matching the receipt's scenario_key.",
    )
    turn = serializers.IntegerField(
        min_value=0,
        help_text="Zero-based monotonic turn index within the trial.",
    )
    role = serializers.ChoiceField(
        choices=LiveTurnRole.choices,
        help_text="Speaker role for the turn: caller, agent, worker, or system.",
    )
    participant = serializers.CharField(
        allow_blank=True,
        max_length=120,
        help_text="Display name or participant identifier for the speaker.",
    )
    start_ms = serializers.IntegerField(
        min_value=0,
        help_text="Monotonic offset in milliseconds from trial start when the turn began.",
    )
    end_ms = serializers.IntegerField(
        min_value=0,
        allow_null=True,
        help_text="Monotonic offset in milliseconds when the turn ended, or null if unknown.",
    )
    text = serializers.CharField(
        allow_blank=True,
        max_length=4000,
        help_text="Redacted utterance or chat message text, capped at 4000 characters.",
    )
    truncated = serializers.BooleanField(
        help_text="True when text or tool previews were truncated to stay within payload limits.",
    )
    interrupted = serializers.BooleanField(
        help_text="True when the utterance was interrupted by caller barge-in.",
    )
    tool_calls = LiveTurnToolCallSerializer(
        many=True,
        max_length=100,  # type: ignore[call-arg]
        help_text="Inline tool calls executed during this turn (empty list when none).",
    )
    handoff = LiveTurnHandoffSerializer(
        allow_null=True,
        help_text="Multi-agent handoff triggered during this turn, or null.",
    )


class AlkScenarioGradingPayloadSerializer(serializers.Serializer):
    """Payload emitted when a trial's call finishes and grading starts."""

    scenario_key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Trial execution_key transitioning from active call to grading.",
    )


class AlkProviderPausedPayloadSerializer(serializers.Serializer):
    """Payload emitted when a provider 429 or 503 pauses new calls."""

    provider = serializers.CharField(
        min_length=1,
        max_length=64,
        help_text="Voice or agent provider currently throttling requests.",
    )
    status_code = serializers.ChoiceField(
        choices=(429, 503),
        help_text="HTTP throttle status code returned by the provider (429 or 503).",
    )
    retry_after_s = serializers.IntegerField(
        min_value=0,
        max_value=3600,
        help_text="Seconds until the guest resumes launching calls.",
    )
    queued = serializers.IntegerField(
        min_value=0,
        help_text="Number of queued trials held while the provider pause is active.",
    )


class AlkProviderResumedPayloadSerializer(serializers.Serializer):
    """Payload emitted when provider throttling clears and queued calls resume."""

    provider = serializers.CharField(
        min_length=1,
        max_length=64,
        help_text="Provider whose throttle pause has cleared.",
    )


class AlkCallMonitorPayloadSerializer(serializers.Serializer):
    """Guest-submitted monitor payload; sensitive monitor fields MUST be redacted before DB storage."""

    scenario_key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Trial execution_key for the live monitored call.",
    )
    provider = serializers.ChoiceField(
        choices=CallMonitorProvider.choices,
        help_text="Monitor provider (vapi or livekit).",
    )
    listen_url = serializers.RegexField(
        r"^wss?://",
        min_length=1,
        max_length=2048,
        required=False,
        allow_null=True,
        default=None,
        help_text="Ephemeral Vapi capability WebSocket URL for live listening; never stored in clear.",
    )
    room_name = serializers.CharField(
        min_length=1,
        max_length=255,
        required=False,
        allow_null=True,
        default=None,
        help_text="LiveKit room name for universal live listening; redacted before DB storage.",
    )
    livekit_url = serializers.RegexField(
        r"^wss?://",
        min_length=1,
        max_length=2048,
        required=False,
        allow_null=True,
        default=None,
        help_text="LiveKit WebSocket server origin for universal live listening; redacted before DB storage.",
    )
    expires_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the listen monitor expires, or null if tied to call lifetime.",
    )

    def validate(self, attrs):
        provider = attrs.get("provider")
        listen_url = attrs.get("listen_url")
        room_name = attrs.get("room_name")
        livekit_url = attrs.get("livekit_url")
        if provider == CallMonitorProvider.VAPI.value:
            if not listen_url:
                raise serializers.ValidationError(
                    {"listen_url": "listen_url is required when provider is vapi."}
                )
            if room_name is not None or livekit_url is not None:
                raise serializers.ValidationError(
                    "room_name and livekit_url are not allowed when provider is vapi."
                )
        elif provider == CallMonitorProvider.LIVEKIT.value:
            if not room_name:
                raise serializers.ValidationError(
                    {"room_name": "room_name is required when provider is livekit."}
                )
            if not livekit_url:
                raise serializers.ValidationError(
                    {"livekit_url": "livekit_url is required when provider is livekit."}
                )
            if listen_url is not None:
                raise serializers.ValidationError(
                    {
                        "listen_url": "listen_url is not allowed when provider is livekit."
                    }
                )
        return attrs


class LiveCallMonitorRedactedPayloadSerializer(serializers.Serializer):
    """Redacted call_monitor payload stored in HostedHarnessEvent and sent to clients."""

    scenario_key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Trial execution_key for the live monitored call.",
    )
    provider = serializers.ChoiceField(
        choices=CallMonitorProvider.choices,
        help_text="Monitor provider (vapi or livekit).",
    )
    expires_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the listen monitor expires, or null if tied to call lifetime.",
    )
    redacted = serializers.BooleanField(
        help_text="Always true; confirms capability URLs and LiveKit monitor details were stripped before persistence and broadcast.",
    )


# --- Live Snapshot (GET /simulate/v3/test-executions/{test_execution_id}/live/) -------


class LiveRunAgentSerializer(serializers.Serializer):
    """Stage routing and provider metadata for the run's agent."""

    type_stage = serializers.ChoiceField(
        choices=LiveStageType.choices,
        help_text="Live stage view to render: call, chat, or tool_log.",
    )
    connector = serializers.ChoiceField(
        choices=LiveAgentConnector.choices,
        help_text="Backend agent connector or source kind driving this run.",
    )
    provider = serializers.CharField(
        allow_null=True,
        max_length=64,
        help_text="External voice/chat provider name (e.g. vapi, retell, livekit), or null.",
    )
    multi_agent = serializers.BooleanField(
        help_text="True when the agent declares workers and should render participant lanes.",
    )


class LiveRunVersionsSerializer(serializers.Serializer):
    """Human-readable version labels pinned to the run."""

    agent_label = serializers.CharField(
        allow_null=True,
        max_length=255,
        help_text="Pinned agent version label, or null when unversioned.",
    )
    environment_label = serializers.CharField(
        allow_null=True,
        max_length=255,
        help_text="Pinned environment version label, or null when unversioned.",
    )
    suite_label = serializers.CharField(
        allow_null=True,
        max_length=255,
        help_text="Pinned scenario suite version label, or null when unversioned.",
    )


class LiveRunCountsSerializer(serializers.Serializer):
    """Run trial counts obeying done == passed + failed + not_scored and total == sum of states."""

    total = serializers.IntegerField(
        min_value=0,
        help_text="Total trials allocated to this run.",
    )
    queued = serializers.IntegerField(
        min_value=0,
        help_text="Trials waiting to start.",
    )
    running = serializers.IntegerField(
        min_value=0,
        help_text="Trials with an active call or conversation.",
    )
    grading = serializers.IntegerField(
        min_value=0,
        help_text="Trials whose call ended and are currently grading.",
    )
    done = serializers.IntegerField(
        min_value=0,
        help_text="Completed trials (always equals passed + failed + not_scored).",
    )
    passed = serializers.IntegerField(
        min_value=0,
        help_text="Done trials whose agent verdict is passed.",
    )
    failed = serializers.IntegerField(
        min_value=0,
        help_text="Done trials whose agent verdict is failed.",
    )
    not_scored = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Completed trials excluded from agent scoring (verdict='unmeasured' for "
            "unmeasured/inconclusive/no_score or post-call grading/artifact errors); "
            "counted in done and not resumable."
        ),
    )
    interrupted = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Trials that did not complete due to stop, connectivity/infra/env/simulator "
            "failure, or unrecovered provider_rate_limited (verdict=null, outside done, resumable)."
        ),
    )
    not_started = serializers.IntegerField(
        min_value=0,
        help_text="Trials that never started because the run ended early (verdict=null, outside done, resumable).",
    )

    def validate(self, attrs):
        done_sum = attrs["passed"] + attrs["failed"] + attrs["not_scored"]
        if attrs["done"] != done_sum:
            raise serializers.ValidationError(
                {
                    "done": (
                        f"done ({attrs['done']}) must equal passed + failed + "
                        f"not_scored ({done_sum})."
                    )
                }
            )
        state_sum = (
            attrs["queued"]
            + attrs["running"]
            + attrs["grading"]
            + attrs["done"]
            + attrs["interrupted"]
            + attrs["not_started"]
        )
        if attrs["total"] != state_sum:
            raise serializers.ValidationError(
                {
                    "total": (
                        f"total ({attrs['total']}) must equal queued + running + "
                        f"grading + done + interrupted + not_started ({state_sum})."
                    )
                }
            )
        return attrs


class LiveRunCriticalCountsSerializer(serializers.Serializer):
    """Progress counters for trials marked critical (must-pass)."""

    total = serializers.IntegerField(
        min_value=0,
        help_text="Total critical trials in this run.",
    )
    passed = serializers.IntegerField(
        min_value=0,
        help_text="Critical trials that passed.",
    )
    failed = serializers.IntegerField(
        min_value=0,
        help_text="Critical trials that failed.",
    )

    def validate(self, attrs):
        if attrs["passed"] + attrs["failed"] > attrs["total"]:
            raise serializers.ValidationError(
                {"total": ("passed + failed must not exceed total critical trials.")}
            )
        return attrs


class LiveRunPauseSerializer(serializers.Serializer):
    """Active provider throttling pause banner state on the run."""

    provider = serializers.CharField(
        min_length=1,
        max_length=64,
        help_text="Provider returning throttle responses.",
    )
    status_code = serializers.ChoiceField(
        choices=(429, 503),
        help_text="HTTP throttle status code returned by the provider.",
    )
    retry_after_s = serializers.IntegerField(
        min_value=0,
        max_value=3600,
        help_text="Seconds before calls resume.",
    )
    since = serializers.DateTimeField(
        help_text="Timestamp when the active pause began.",
    )


class LiveRunEpochSerializer(serializers.Serializer):
    """Epoch (improvement run) context when this run is linked to an AgentFixRun."""

    fix_run_id = serializers.UUIDField(
        help_text="ID of the parent AgentFixRun (Epoch).",
    )
    issue_id = serializers.CharField(
        allow_null=True,
        max_length=255,
        help_text="Source Error Feed issue identifier, or null when not launched from an issue.",
    )
    step = serializers.ChoiceField(
        choices=LiveEpochStep.choices,
        help_text="Epoch stage this run belongs to (e.g. reproduce, verify).",
    )
    url = serializers.CharField(
        max_length=1024,
        help_text="App-relative path to the Epoch progress page.",
    )


class LiveRunGroupRefSerializer(serializers.Serializer):
    """Reference to the run group containing this run."""

    id = serializers.UUIDField(
        help_text="Run group ID.",
    )
    member_count = serializers.IntegerField(
        min_value=1,
        help_text="Total number of environment runs in this group.",
    )
    position = serializers.IntegerField(
        min_value=1,
        help_text="One-based position of this run inside the group.",
    )


class LiveRunListenCapabilitySerializer(serializers.Serializer):
    """Run-level availability of Vapi Listen live."""

    available = serializers.BooleanField(
        help_text="True when at least one active call currently has a live listen stream.",
    )
    reason = serializers.ChoiceField(
        choices=LiveListenUnavailableReason.choices,
        allow_null=True,
        help_text="Why Listen live is unavailable, or null when available is true.",
    )


class LiveTrialEndedReasonSerializer(serializers.Serializer):
    """Mapped non-agent or terminal ended reason for a trial row."""

    code = serializers.CharField(
        min_length=1,
        max_length=128,
        help_text="Canonical failure or stop code.",
    )
    domain = serializers.ChoiceField(
        choices=HARNESS_FAILURE_DOMAINS,
        help_text="Failure attribution domain (agent, connectivity, infrastructure, etc.).",
    )
    text = serializers.CharField(
        min_length=1,
        max_length=500,
        help_text="Plain-English explanation rendered in the scenario list.",
    )


class LiveTrialRowSerializer(serializers.Serializer):
    """Single trial row inside the live snapshot and public shared report."""

    call_execution_id = serializers.UUIDField(
        help_text="CallExecution ID for this trial.",
    )
    scenario_id = serializers.UUIDField(
        allow_null=True,
        help_text="Source scenario registration UUID, or null when absent.",
    )
    scenario_key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Stable execution_key matching receipts and live events.",
    )
    scenario_name = serializers.CharField(
        max_length=512,
        help_text="Human-readable scenario title.",
    )
    persona_label = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        max_length=255,
        help_text="Persona label for the simulated caller, or null.",
    )
    trial_index = serializers.IntegerField(
        min_value=1,
        help_text="One-based trial repeat index for this scenario.",
    )
    attempt_number = serializers.IntegerField(
        min_value=1,
        required=False,
        default=1,
        help_text="One-based job attempt number on which this trial ran or is running.",
    )
    critical = serializers.BooleanField(
        help_text="True when this scenario is marked critical (must-pass).",
    )
    state = serializers.ChoiceField(
        choices=LiveTrialState.choices,
        help_text="Execution lifecycle state apart from verdict.",
    )
    verdict = serializers.ChoiceField(
        choices=LiveTrialVerdict.choices,
        allow_null=True,
        help_text=(
            "Agent verdict once state=='done' (passed, failed, or unmeasured for "
            "completed-but-unscorable trials); must be null for every non-done state."
        ),
    )
    ended_reason = LiveTrialEndedReasonSerializer(
        allow_null=True,
        help_text="Mapped ended reason when interrupted, not started, or errored; null otherwise.",
    )
    started_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the trial started, or null while queued/not started.",
    )
    ended_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the trial ended, or null while still running.",
    )
    duration_ms = serializers.IntegerField(
        min_value=0,
        allow_null=True,
        required=False,
        default=None,
        help_text="Authoritative trial duration in milliseconds, or null before completion.",
    )
    turn_count = serializers.IntegerField(
        min_value=0,
        help_text="Number of turns observed for this trial so far.",
    )

    def validate(self, attrs):
        state = attrs["state"]
        verdict = attrs["verdict"]
        if state == LiveTrialState.DONE.value and verdict is None:
            raise serializers.ValidationError(
                {
                    "verdict": (
                        "verdict must be passed, failed, or unmeasured when state is 'done'."
                    )
                }
            )
        if state != LiveTrialState.DONE.value and verdict is not None:
            raise serializers.ValidationError(
                {
                    "verdict": (
                        f"verdict must be null when state is '{state}' (only 'done' carries a verdict)."
                    )
                }
            )
        return attrs


class LiveRunSummarySerializer(serializers.Serializer):
    """Derived live run state inside the snapshot payload."""

    test_execution_id = serializers.UUIDField(
        help_text="TestExecution ID for this simulation run.",
    )
    run_test_id = serializers.UUIDField(
        help_text="Parent RunTest ID.",
    )
    environment_id = serializers.UUIDField(
        allow_null=True,
        help_text="Harness environment ID, or null for non-environment runs.",
    )
    ordinal = serializers.IntegerField(
        min_value=1,
        help_text="One-based ordinal of this run within its environment.",
    )
    status = serializers.ChoiceField(
        choices=LiveRunStatus.choices,
        help_text="Derived run lifecycle status.",
    )
    started_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the run started, or null while queued.",
    )
    ended_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the run reached a terminal status, or null while active.",
    )
    last_event_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp of the last guest-originated event; never updated by platform polls.",
    )
    agent = LiveRunAgentSerializer(
        help_text="Stage type, connector, provider, and multi-agent metadata.",
    )
    versions = LiveRunVersionsSerializer(
        help_text="Pinned version labels for the agent, environment, and suite.",
    )
    counts = LiveRunCountsSerializer(
        help_text="Aggregate trial state and verdict counters.",
    )
    critical = LiveRunCriticalCountsSerializer(
        help_text="Aggregate counters for critical (must-pass) trials.",
    )
    pause = LiveRunPauseSerializer(
        allow_null=True,
        help_text="Active provider rate-limit pause details, or null when not paused.",
    )
    stop = RunStopSerializer(
        allow_null=True,
        help_text="Most recent stop record for this run, or null if never stopped.",
    )
    stops = RunStopSerializer(
        many=True,
        help_text="Full stop history for this run, ordered newest first.",
    )
    resume = RunResumeSerializer(
        help_text="Resume eligibility and prior resume history for this run.",
    )
    epoch = LiveRunEpochSerializer(
        allow_null=True,
        help_text="Parent Epoch context when this run is part of an improvement run, else null.",
    )
    group = LiveRunGroupRefSerializer(
        allow_null=True,
        help_text="Parent run group reference when launched across multiple environments, else null.",
    )
    listen_live = LiveRunListenCapabilitySerializer(
        help_text="Whether live audio listening is currently available for this run.",
    )


class LiveRunSnapshotSerializer(serializers.Serializer):
    """Snapshot returned by GET /simulate/v3/test-executions/{test_execution_id}/live/."""

    cursor = serializers.CharField(
        allow_blank=True,
        max_length=128,
        help_text=(
            "Opaque cursor for subsequent /live/events/?after= catch-up "
            "(str(seq) of the highest platform-assigned live-view seq, or '' when empty)."
        ),
    )
    server_now = serializers.DateTimeField(
        help_text="Authoritative server clock used to compute stalled-heartbeat elapsed time.",
    )
    run = LiveRunSummarySerializer(
        help_text="Derived run-level live metadata, counts, banners, and stop/resume state.",
    )
    trials = LiveTrialRowSerializer(
        many=True,
        max_length=MAX_LIVE_VIEW_TRIALS,  # type: ignore[call-arg]
        help_text=(
            "Per-trial live state and verdict rows in suite/trial order "
            f"(bounded to at most {MAX_LIVE_VIEW_TRIALS} trials per run in v1)."
        ),
    )


# --- Live Events & WebSocket frames ---------------------------------------------------


class LiveRunEventsQuerySerializer(StrictInputSerializer):
    """Query parameters for GET /simulate/v3/test-executions/{test_execution_id}/live/events/."""

    after = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=128,
        help_text=(
            "Opaque cursor from /live/ or a prior /live/events/ response (str(seq)); "
            "returns events strictly after this platform-assigned sequence number."
        ),
    )
    limit = serializers.IntegerField(
        required=False,
        default=200,
        min_value=1,
        max_value=500,
        help_text="Maximum number of live events to return (1..500, default 200).",
    )
    scenario_key = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=255,
        help_text="Optional execution_key filter to return events for a single trial.",
    )


class LiveRunEventSerializer(serializers.Serializer):
    """One live-view event item served by /live/events/ and pushed over WebSocket."""

    seq = serializers.IntegerField(
        min_value=1,
        help_text=(
            "Platform-assigned 1-based per-run sequence counter, strictly contiguous across "
            "LiveViewEventType events (assigned inside the ingest transaction via select_for_update)."
        ),
    )
    type = serializers.ChoiceField(
        choices=LiveViewEventType.choices,
        help_text="Live-view event type; noisy log events are excluded.",
    )
    at = serializers.DateTimeField(
        help_text="Timestamp when the event was recorded.",
    )
    scenario_key = serializers.CharField(
        allow_null=True,
        max_length=255,
        help_text="Trial execution_key for per-trial events, or null for run-level events.",
    )
    payload = serializers.DictField(
        child=JsonValueField(allow_null=True),
        help_text="Event-type-specific payload (redacted for call_monitor; never contains listen_url).",
    )


class LiveRunEventsResponseSerializer(serializers.Serializer):
    """Cursor-paginated live events response."""

    events = LiveRunEventSerializer(
        many=True,
        help_text="Live events in ascending contiguous seq order.",
    )
    cursor = serializers.CharField(
        allow_blank=True,
        max_length=128,
        help_text="Opaque cursor after the last returned event (str(seq), or '' when empty).",
    )
    has_more = serializers.BooleanField(
        help_text="True when additional events exist beyond this page.",
    )


class LiveWsEventFrameSerializer(serializers.Serializer):
    """Server-to-client WebSocket event push frame."""

    type = serializers.ChoiceField(
        choices=(LiveWsFrameType.EVENT.value,),
        help_text="Frame discriminator, always 'event'.",
    )
    seq = serializers.IntegerField(
        min_value=1,
        help_text=(
            "Platform-assigned contiguous per-run live-view sequence number matching event.seq; "
            "clients trigger REST catch-up when frame.seq > last_seq + 1."
        ),
    )
    event = LiveRunEventSerializer(
        help_text="Live-view event payload identical to /live/events/ items.",
    )


class LiveWsResyncFrameSerializer(serializers.Serializer):
    """Server-to-client WebSocket frame instructing the client to catch up via REST."""

    type = serializers.ChoiceField(
        choices=(LiveWsFrameType.RESYNC.value,),
        help_text="Frame discriminator, always 'resync'.",
    )


# --- Per-Trial Live Evidence ----------------------------------------------------------


class LiveTrialSubGoalSerializer(serializers.Serializer):
    """Sub-goal status displayed in the live trial side panel."""

    name = serializers.CharField(
        max_length=255,
        help_text="Sub-goal name.",
    )
    passed = serializers.BooleanField(
        allow_null=True,
        help_text="True if held, false if failed, or null while pending/unmeasured.",
    )
    result = serializers.ChoiceField(
        choices=LiveTrialSubGoalResult.choices,
        help_text="Normalized sub-goal result state.",
    )
    reason = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="Explanation for why the sub-goal held or failed, or null.",
    )
    judged = serializers.BooleanField(
        help_text="True when settled by an LLM judge; false for deterministic checks.",
    )


class LiveTrialEvalSerializer(serializers.Serializer):
    """Evaluation score or checkpoint displayed in the live trial side panel."""

    id = serializers.CharField(
        max_length=255,
        help_text="Evaluation identifier.",
    )
    name = serializers.CharField(
        max_length=255,
        help_text="Human-readable evaluation name.",
    )
    kind = serializers.ChoiceField(
        choices=LiveTrialEvalKind.choices,
        help_text="Evaluation kind: metric, checkpoint, or evaluation.",
    )
    score = serializers.FloatField(
        allow_null=True,
        help_text="Numeric evaluation score when applicable, else null.",
    )
    passed = serializers.BooleanField(
        allow_null=True,
        help_text="Boolean pass verdict when applicable, else null.",
    )
    reason = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="Evaluation explanation text, or null.",
    )
    status = serializers.ChoiceField(
        choices=EVAL_STATUSES,
        help_text="Scoring status of this evaluation.",
    )
    required = serializers.BooleanField(  # type: ignore[assignment]
        help_text="True when failing this evaluation fails the trial.",
    )


class LiveTrialRecordingSerializer(serializers.Serializer):
    """Audio recording URLs available once the trial's receipt and artifacts land."""

    combined_url = serializers.URLField(
        allow_null=True,
        help_text="Signed URL for the combined call recording, or null.",
    )
    stereo_url = serializers.URLField(
        allow_null=True,
        help_text="Signed URL for the stereo recording (caller left, agent right), or null.",
    )
    customer_url = serializers.URLField(
        allow_null=True,
        help_text="Signed URL for the isolated caller audio track, or null.",
    )
    assistant_url = serializers.URLField(
        allow_null=True,
        help_text="Signed URL for the isolated agent audio track, or null.",
    )
    duration_ms = serializers.IntegerField(
        min_value=0,
        allow_null=True,
        help_text="Monotonic recording duration in milliseconds, or null.",
    )


class LiveTrialListenSerializer(serializers.Serializer):
    """Live audio monitoring handle for an active voice trial (members only)."""

    available = serializers.BooleanField(
        help_text="True when an active live listen stream or room token is ready for this trial.",
    )
    mode = serializers.ChoiceField(
        choices=LiveListenMode.choices,
        allow_null=True,
        required=False,
        help_text="Live audio transport mode (vapi_ws or livekit), or null when unavailable.",
    )
    provider = serializers.ChoiceField(
        choices=CallMonitorProvider.choices,
        allow_null=True,
        required=False,
        help_text="Monitor provider (vapi or livekit), or null when unavailable.",
    )
    url = serializers.CharField(
        allow_null=True,
        required=False,
        max_length=2048,
        help_text="Ephemeral Vapi capability WebSocket URL while live; null otherwise. Never logged or shared.",
    )
    livekit_url = serializers.CharField(
        allow_null=True,
        required=False,
        max_length=2048,
        help_text="LiveKit WebSocket server origin for subscribe-only live listening; null otherwise.",
    )
    livekit_token = serializers.CharField(
        allow_null=True,
        required=False,
        max_length=4096,
        help_text="Short-lived subscribe-only hidden LiveKit viewer JWT; null otherwise. Never logged or shared.",
    )
    expires_at = serializers.DateTimeField(
        allow_null=True,
        required=False,
        help_text="RFC 3339 UTC timestamp when the listen URL or viewer token expires, or null.",
    )
    reason = serializers.ChoiceField(
        choices=LiveListenUnavailableReason.choices,
        allow_null=True,
        required=False,
        help_text="Why live listening is unavailable, or null when available.",
    )


class LiveTrialEvidenceResponseSerializer(serializers.Serializer):
    """Per-trial live evidence returned by GET .../live/trials/{call_execution_id}/."""

    turns = LiveScenarioTurnSerializer(
        many=True,
        help_text="Ordered conversation turns (live events while running; receipt transcript once final).",
    )
    subgoals = LiveTrialSubGoalSerializer(
        many=True,
        help_text="Sub-goal results for this trial (empty list until graded).",
    )
    evals = LiveTrialEvalSerializer(
        many=True,
        help_text="Evaluation results for this trial (empty list until graded).",
    )
    recording = LiveTrialRecordingSerializer(
        allow_null=True,
        help_text="Recording tracks once artifacts are sealed, or null while live.",
    )
    listen = LiveTrialListenSerializer(
        help_text="Live audio monitoring availability and capability URL (members only).",
    )
    final = serializers.BooleanField(
        help_text="True once the trial's receipt has landed and overrides live turn projections.",
    )


# --- Submit outcomes & Idempotency lookup ---------------------------------------------


class RunNotCreatedErrorSerializer(serializers.Serializer):
    """503 refusal returned when the scheduler refused before any workflow started."""

    code = serializers.ChoiceField(
        choices=(RunSubmitOutcomeCode.RUN_NOT_CREATED.value,),
        help_text="Stable refusal code confirming nothing was persisted or charged.",
    )
    detail = serializers.CharField(
        max_length=500,
        help_text="Plain-English message explaining why the run was not created.",
    )


class RunSubmitUnconfirmedSerializer(serializers.Serializer):
    """202 response returned when dispatch timed out and run confirmation is pending."""

    code = serializers.ChoiceField(
        choices=(RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value,),
        help_text="Stable code indicating the client should look up the run by idempotency key.",
    )
    idempotency_key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Idempotency key to pass to GET .../runs/by-idempotency-key/?key=.",
    )
    environment_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Environment ID of the committed child run when known.",
    )
    run_test_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="RunTest ID of the committed child run when known.",
    )
    test_execution_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="TestExecution ID of the committed child run when known.",
    )


class HarnessRunSubmitResponseSerializer(serializers.Serializer):
    """202 response union for POST /simulate/api/harness-environments/{id}/run/."""

    class Meta:
        swagger_schema_fields = {
            "type": "object",
            "description": (
                "Either a confirmed HarnessRunCreateResponse or a RunSubmitUnconfirmed "
                "outcome when workflow dispatch timed out. Both return HTTP 202; clients "
                "discriminate by checking body.code === 'run_submit_unconfirmed'."
            ),
            "properties": {
                "code": {
                    "type": "string",
                    "enum": [RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value],
                    "description": "Present only when submission confirmation timed out.",
                },
                "idempotency_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                    "description": "Present only when code is run_submit_unconfirmed.",
                },
                "environment_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "Present on a confirmed run creation.",
                },
                "job_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "Present on a confirmed run creation.",
                },
                "run_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "Present on a confirmed run creation.",
                },
                "run_test_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "Present on a confirmed run creation.",
                },
                "test_execution_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "Present on a confirmed run creation.",
                },
            },
            "x-anyOf": [
                {"$ref": "#/definitions/HarnessRunCreateResponse"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["code", "idempotency_key"],
                    "properties": {
                        "code": {
                            "type": "string",
                            "enum": [RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value],
                            "description": (
                                "Stable code indicating the client should look up "
                                "the run by idempotency key."
                            ),
                        },
                        "idempotency_key": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 255,
                            "description": (
                                "Idempotency key to pass to "
                                "GET .../runs/by-idempotency-key/?key=."
                            ),
                        },
                        "environment_id": {
                            "type": "string",
                            "format": "uuid",
                            "x-nullable": True,
                            "description": "Environment ID of the committed child run when known.",
                        },
                        "run_test_id": {
                            "type": "string",
                            "format": "uuid",
                            "x-nullable": True,
                            "description": "RunTest ID of the committed child run when known.",
                        },
                        "test_execution_id": {
                            "type": "string",
                            "format": "uuid",
                            "x-nullable": True,
                            "description": "TestExecution ID of the committed child run when known.",
                        },
                    },
                },
            ],
        }

    def to_internal_value(self, data):
        serializer: serializers.Serializer
        if (
            isinstance(data, dict)
            and data.get("code") == RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value
        ):
            serializer = RunSubmitUnconfirmedSerializer(data=data)
        else:
            serializer = HarnessRunCreateResponseSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def to_representation(self, instance):
        if (
            isinstance(instance, dict)
            and instance.get("code")
            == RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value
        ):
            return RunSubmitUnconfirmedSerializer(instance).data
        return HarnessRunCreateResponseSerializer(instance).data


class RunByIdempotencyKeyQuerySerializer(StrictInputSerializer):
    """Query parameters for GET /simulate/api/harness-environments/{id}/runs/by-idempotency-key/."""

    key = serializers.CharField(
        min_length=1,
        max_length=255,
        help_text="Idempotency-Key header value originally submitted to POST .../run/.",
    )


class RunByIdempotencyKeyResponseSerializer(serializers.Serializer):
    """Submitted run resolved from an idempotency key."""

    run_test_id = serializers.UUIDField(
        help_text="RunTest ID of the submitted run.",
    )
    test_execution_id = serializers.UUIDField(
        help_text="TestExecution ID of the submitted run.",
    )
    status = serializers.ChoiceField(
        choices=LiveRunStatus.choices,
        help_text="Current derived LiveRunStatus of the submitted run.",
    )


# --- Resume Plan ----------------------------------------------------------------------


class ResumePlanTrialSerializer(serializers.Serializer):
    """One unfinished trial that will restart from its seed on resume."""

    scenario_key = serializers.CharField(
        required=False,
        max_length=255,
        help_text="Execution scenario_key of the unfinished trial.",
    )
    scenario_name = serializers.CharField(
        max_length=512,
        help_text="Human-readable name of the scenario to restart.",
    )
    trial_index = serializers.IntegerField(
        min_value=1,
        help_text="One-based trial repeat index that will restart from its seed.",
    )


class RunResumePlanResponseSerializer(serializers.Serializer):
    """Confirmation payload for Retry N interrupted (resume in place)."""

    unfinished = ResumePlanTrialSerializer(
        many=True,
        help_text="Unfinished trials that will restart from their seed.",
    )
    finished_count = serializers.IntegerField(
        min_value=0,
        help_text="Finished trials that will remain untouched and will not be charged again.",
    )
    external_action_tools = serializers.ListField(
        child=serializers.CharField(max_length=255),
        help_text="Tools flagged as reaching live external systems that could repeat on retry.",
    )


# --- Cost Read Model ------------------------------------------------------------------


class RunCostActionRowSerializer(serializers.Serializer):
    """One metered action row in the run cost breakdown."""

    action = serializers.CharField(
        max_length=128,
        help_text="Metered action identifier (e.g. voice_call, text_call, grading).",
    )
    quantity = serializers.FloatField(
        min_value=0.0,
        help_text="Measured quantity billed for this action.",
    )
    unit = serializers.CharField(
        max_length=64,
        help_text="Unit of measurement for quantity (e.g. minutes, tokens, trials).",
    )
    rate = serializers.FloatField(
        min_value=0.0,
        help_text="Credits charged per unit.",
    )
    credits = serializers.FloatField(
        min_value=0.0,
        help_text="Total credits attributed to this action.",
    )
    share = serializers.FloatField(
        min_value=0.0,
        max_value=1.0,
        help_text="Fraction of credits_total represented by this action (0.0 to 1.0).",
    )


class RunCostNotInTotalRowSerializer(serializers.Serializer):
    """External or non-billed line item excluded from Future AGI credit totals."""

    item = serializers.CharField(
        max_length=255,
        help_text="Description of the external or unbilled usage item.",
    )
    status = serializers.ChoiceField(
        choices=RunCostNotInTotalStatus.choices,
        help_text="Why this item is excluded from credits_total.",
    )
    amount = serializers.FloatField(
        min_value=0.0,
        allow_null=True,
        help_text="Reported external amount when available, or null.",
    )
    currency = serializers.CharField(
        max_length=16,
        allow_null=True,
        help_text="ISO currency code (e.g. USD) when amount is monetary, or null.",
    )


class RunCostHistoryRowSerializer(serializers.Serializer):
    """One timestamped entry in the run's cost ledger history."""

    at = serializers.DateTimeField(
        help_text="Timestamp of the metering or seal event.",
    )
    event = serializers.CharField(
        max_length=255,
        help_text="Plain-English description of the cost event.",
    )
    credits = serializers.FloatField(
        min_value=0.0,
        help_text="Credits delta or cumulative total recorded at this event.",
    )


class RunCostResponseSerializer(serializers.Serializer):
    """Actual run cost breakdown returned by GET .../cost/ (D5: actuals only)."""

    credits_total = serializers.FloatField(
        min_value=0.0,
        help_text="Actual Future AGI credits accrued for this run.",
    )
    state = serializers.ChoiceField(
        choices=RunCostState.choices,
        help_text="provisional until usage is sealed and provider usage settles; then final.",
    )
    final_reason = serializers.CharField(
        allow_null=True,
        max_length=255,
        help_text="Explanation of provisional status or finalization basis, or null.",
    )
    by_action = RunCostActionRowSerializer(
        many=True,
        help_text="Per-action credit breakdown whose credits sum to credits_total.",
    )
    not_in_total = RunCostNotInTotalRowSerializer(
        many=True,
        help_text="External provider or customer-host items excluded from credits_total.",
    )
    history = RunCostHistoryRowSerializer(
        many=True,
        help_text="Chronological metering and seal events for this run.",
    )


# --- Run Groups -----------------------------------------------------------------------


class SimulationRunGroupMemberErrorSerializer(serializers.Serializer):
    """Per-environment failure reported when launching or reading a run group member."""

    code = serializers.CharField(
        max_length=128,
        help_text="Machine-readable refusal or failure code for this member.",
    )
    message = serializers.CharField(
        max_length=500,
        help_text="Plain-English explanation of why this environment did not start.",
    )


class SimulationRunGroupCreateRequestSerializer(StrictInputSerializer):
    """Request body for POST /simulate/api/run-groups/."""

    environment_ids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        max_length=20,
        help_text="One to twenty environment IDs to run together in a group.",
    )
    scenario_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        allow_empty=False,
        max_length=1000,
        required=False,
        help_text="Optional scenario keys to run in each environment; omit for all scenarios.",
    )
    split = serializers.ChoiceField(
        choices=TaskSplit.choices,
        required=False,
        allow_null=True,
        help_text="Optional locked-version split to run across the group.",
    )
    trials = serializers.IntegerField(
        min_value=1,
        max_value=20,
        default=1,
        required=False,
        help_text="Number of repeat trials per scenario (1..20, default 1).",
    )
    seed = RunSeedField(
        required=False,
        allow_null=True,
        help_text="Optional 63-bit unsigned decimal seed shared across group members.",
    )
    agent_version_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional agent version ID override applied to compatible group members.",
    )
    environment_version_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional environment version ID override.",
    )
    suite_version_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional scenario suite version ID override.",
    )


class SimulationRunGroupCreatedRunSerializer(serializers.Serializer):
    """Outcome for one environment submitted as part of a run group."""

    environment_id = serializers.UUIDField(
        help_text="Environment ID requested in the group.",
    )
    run_test_id = serializers.UUIDField(
        allow_null=True,
        help_text="Created RunTest ID, or null if this member failed to start.",
    )
    test_execution_id = serializers.UUIDField(
        allow_null=True,
        help_text="Created TestExecution ID, or null if this member failed to start.",
    )
    status = serializers.ChoiceField(
        choices=RunGroupMemberStatus.choices,
        help_text="queued when the member run started; failed when refused.",
    )
    error = SimulationRunGroupMemberErrorSerializer(
        allow_null=True,
        help_text="Per-member refusal details when status is failed; null otherwise.",
    )


class SimulationRunGroupCreateResponseSerializer(serializers.Serializer):
    """202 response for POST /simulate/api/run-groups/."""

    group_id = serializers.UUIDField(
        help_text="Newly created RunGroup ID.",
    )
    runs = SimulationRunGroupCreatedRunSerializer(
        many=True,
        help_text="Per-environment launch outcomes in request order, including any partial failures.",
    )


class SimulationRunGroupMemberSerializer(serializers.Serializer):
    """One environment run inside GET /simulate/api/run-groups/{group_id}/."""

    environment_id = serializers.UUIDField(
        help_text="Environment ID for this group member.",
    )
    environment_name = serializers.CharField(
        max_length=255,
        help_text="Display name of the environment.",
    )
    position = serializers.IntegerField(
        min_value=1,
        help_text="One-based position of this member in the group.",
    )
    run_test_id = serializers.UUIDField(
        allow_null=True,
        help_text="RunTest ID for this member, or null if launch failed.",
    )
    test_execution_id = serializers.UUIDField(
        allow_null=True,
        help_text="TestExecution ID for this member, or null if launch failed.",
    )
    status = serializers.ChoiceField(
        choices=LiveRunStatus.choices,
        help_text="Current derived live status of this member run.",
    )
    counts = LiveRunCountsSerializer(
        allow_null=True,
        help_text="Live trial summary counts for this member, or null if launch failed.",
    )
    error = SimulationRunGroupMemberErrorSerializer(
        allow_null=True,
        help_text="Launch failure details if this member never started, else null.",
    )


class SimulationRunGroupDetailResponseSerializer(serializers.Serializer):
    """Group metadata and per-member live summary counts."""

    group_id = serializers.UUIDField(
        help_text="RunGroup ID.",
    )
    created_at = serializers.DateTimeField(
        help_text="Timestamp when the run group was created.",
    )
    member_count = serializers.IntegerField(
        min_value=1,
        help_text="Total environments included in this group.",
    )
    members = SimulationRunGroupMemberSerializer(
        many=True,
        help_text="Ordered list of group members with their live status and counts.",
    )


# --- Share Link & Public Read-Only Report ---------------------------------------------


class RunShareCreateRequestSerializer(StrictInputSerializer):
    """Request body for POST /simulate/v3/test-executions/{test_execution_id}/share/."""

    expires_in_days = serializers.IntegerField(
        min_value=1,
        max_value=365,
        required=False,
        allow_null=True,
        default=None,
        help_text="Optional expiration window in days (1..365); null creates a non-expiring link until revoked.",
    )


class RunShareResponseSerializer(serializers.Serializer):
    """Active read-only share link for a finished run."""

    token = serializers.CharField(
        min_length=1,
        max_length=128,
        help_text="Opaque share token resolving the public read-only report.",
    )
    url = serializers.URLField(
        help_text="Shareable read-only report URL.",
    )
    expires_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Expiration timestamp for this link, or null when it does not expire automatically.",
    )
    created_at = serializers.DateTimeField(
        help_text="Timestamp when the share link was created.",
    )


class SharedRunReportResponseSerializer(serializers.Serializer):
    """Public read-only finished run report (never exposes listen URLs, secrets, or actions)."""

    test_execution_id = serializers.UUIDField(
        help_text="Shared TestExecution ID.",
    )
    environment_name = serializers.CharField(
        max_length=255,
        help_text="Display name of the simulated environment.",
    )
    ordinal = serializers.IntegerField(
        min_value=1,
        help_text="One-based run ordinal within the environment.",
    )
    status = serializers.ChoiceField(
        choices=LiveRunStatus.choices,
        help_text="Final derived status of the shared run.",
    )
    started_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the run started.",
    )
    ended_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Timestamp when the run ended.",
    )
    versions = LiveRunVersionsSerializer(
        help_text="Pinned version labels for the agent, environment, and suite.",
    )
    counts = LiveRunCountsSerializer(
        help_text="Final trial counts obeying count invariants.",
    )
    critical = LiveRunCriticalCountsSerializer(
        help_text="Final critical scenario counts.",
    )
    stops = RunStopSerializer(
        many=True,
        help_text="Recorded stop history for this run, newest first.",
    )
    trials = LiveTrialRowSerializer(
        many=True,
        max_length=MAX_LIVE_VIEW_TRIALS,  # type: ignore[call-arg]
        help_text=(
            "Read-only finished trial summary rows (no live listen URLs; "
            f"bounded to at most {MAX_LIVE_VIEW_TRIALS} trials per run in v1)."
        ),
    )
    shared_at = serializers.DateTimeField(
        help_text="Timestamp when this share link was created.",
    )
    expires_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Expiration timestamp for this share link, or null.",
    )
