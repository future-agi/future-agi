"""Canonical enums and ALK outbound v1.4 JSON Schemas for Simulation Live View."""

from __future__ import annotations

from django.db import models

PROVIDER_RATE_LIMITED_CODE = "provider_rate_limited"
PROVIDER_RATE_LIMITED_DOMAIN = "connectivity"

SIMULATE_LIVE_VIEW_CAPABILITY_ID = "simulate.liveView"

MAX_LIVE_VIEW_TRIALS = 500


class LiveRunStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    STOP_REQUESTED = "stop_requested", "Stop requested"
    STOPPED = "stopped", "Stopped"
    STOP_UNCONFIRMED = "stop_unconfirmed", "Stop not confirmed"
    CLEANUP_FAILED = "cleanup_failed", "Cleanup failed"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    INTERRUPTED = "interrupted", "Interrupted"


TERMINAL_LIVE_RUN_STATUSES = frozenset(
    {
        LiveRunStatus.STOPPED,
        LiveRunStatus.STOP_UNCONFIRMED,
        LiveRunStatus.CLEANUP_FAILED,
        LiveRunStatus.COMPLETED,
        LiveRunStatus.FAILED,
        LiveRunStatus.INTERRUPTED,
    }
)


class LiveStageType(models.TextChoices):
    CALL = "call", "Call player"
    CHAT = "chat", "Chat thread"
    TOOL_LOG = "tool_log", "Tool-call log"


class LiveAgentConnector(models.TextChoices):
    LIVEKIT = "livekit", "LiveKit"
    VAPI = "vapi", "Vapi"
    RETELL = "retell", "Retell"
    RETELL_CHAT = "retell_chat", "Retell Chat"
    PHONE = "phone", "Phone"
    AUTO = "auto", "Auto"
    HOSTED_AGENT = "hosted_agent", "Hosted agent"
    MCP_CLIENT = "mcp_client", "MCP client"
    REMOTE = "remote", "Remote endpoint"
    GITHUB = "github", "GitHub repository"
    ARCHIVE = "archive", "Uploaded archive"


class LiveTrialState(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    GRADING = "grading", "Grading"
    DONE = "done", "Done"
    INTERRUPTED = "interrupted", "Interrupted"
    NOT_STARTED = "not_started", "Not started"


class LiveTrialVerdict(models.TextChoices):
    PASSED = "passed", "Passed"
    FAILED = "failed", "Failed"
    UNMEASURED = "unmeasured", "Unmeasured"


class LiveListenMode(models.TextChoices):
    VAPI_WS = "vapi_ws", "Vapi WebSocket"
    LIVEKIT = "livekit", "LiveKit room"


class LiveListenUnavailableReason(models.TextChoices):
    PROVIDER_UNSUPPORTED = "provider_unsupported", "Provider unsupported"
    NOT_SUPPORTED_FOR_PROVIDER = (
        "not_supported_for_provider",
        "Not supported for provider",
    )
    NOT_CONNECTED = "not_connected", "Not connected"
    NOT_READY = "not_ready", "Not ready"
    CALL_ENDED = "call_ended", "Call ended"
    EXPIRED = "expired", "Expired"
    UNAVAILABLE = "unavailable", "Unavailable"


class LiveEpochStep(models.TextChoices):
    VARIATIONS = "variations", "Variations"
    REPRODUCE = "reproduce", "Reproduce"
    DIAGNOSE = "diagnose", "Diagnose"
    SEARCH = "search", "Search"
    VERIFY = "verify", "Verify"


class LiveTurnRole(models.TextChoices):
    CALLER = "caller", "Caller"
    AGENT = "agent", "Agent"
    WORKER = "worker", "Worker"
    SYSTEM = "system", "System"


class LiveToolCallStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    OK = "ok", "OK"
    ERROR = "error", "Error"


class LiveTrialSubGoalResult(models.TextChoices):
    PASSED = "passed", "Passed"
    FAILED = "failed", "Failed"
    NOT_APPLICABLE = "not_applicable", "Not applicable"
    INCONCLUSIVE = "inconclusive", "Inconclusive"
    UNMEASURED = "unmeasured", "Unmeasured"
    PENDING = "pending", "Pending"


class LiveTrialEvalKind(models.TextChoices):
    METRIC = "metric", "Metric"
    CHECKPOINT = "checkpoint", "Checkpoint"
    EVALUATION = "evaluation", "Evaluation"


class AlkV14EventType(models.TextChoices):
    HEARTBEAT = "heartbeat", "Heartbeat"
    SCENARIO_TURN = "scenario_turn", "Scenario turn"
    SCENARIO_GRADING = "scenario_grading", "Scenario grading"
    PROVIDER_PAUSED = "provider_paused", "Provider paused"
    PROVIDER_RESUMED = "provider_resumed", "Provider resumed"
    CALL_MONITOR = "call_monitor", "Call monitor"


class LiveViewEventType(models.TextChoices):
    STAGE_CHANGED = "stage_changed", "Stage changed"
    PARALLELISM_DEGRADED = "parallelism_degraded", "Parallelism degraded"
    WORLD_UNHEALTHY = "world_unhealthy", "World unhealthy"
    SCENARIO_STARTED = "scenario_started", "Scenario started"
    SCENARIO_RETRIED = "scenario_retried", "Scenario retried"
    CALL_CONNECTED = "call_connected", "Call connected"
    HEARTBEAT = "heartbeat", "Heartbeat"
    SCENARIO_TURN = "scenario_turn", "Scenario turn"
    SCENARIO_GRADING = "scenario_grading", "Scenario grading"
    PROVIDER_PAUSED = "provider_paused", "Provider paused"
    PROVIDER_RESUMED = "provider_resumed", "Provider resumed"
    CALL_MONITOR = "call_monitor", "Call monitor"
    TERMINAL = "terminal", "Terminal"


class LiveWsFrameType(models.TextChoices):
    EVENT = "event", "Event"
    RESYNC = "resync", "Resync"


class CallMonitorProvider(models.TextChoices):
    VAPI = "vapi", "Vapi"
    LIVEKIT = "livekit", "LiveKit"


class RunSubmitOutcomeCode(models.TextChoices):
    RUN_NOT_CREATED = "run_not_created", "Run not created"
    RUN_SUBMIT_UNCONFIRMED = "run_submit_unconfirmed", "Run submit unconfirmed"


class RunCostState(models.TextChoices):
    PROVISIONAL = "provisional", "Provisional"
    FINAL = "final", "Final"


class RunCostNotInTotalStatus(models.TextChoices):
    BILLED_BY_PROVIDER = "billed_by_provider", "Billed by provider"
    CUSTOMER_HOSTED = "customer_hosted", "Customer hosted"
    PENDING = "pending", "Pending"
    NOT_CHARGED = "not_charged", "Not charged"


class RunGroupMemberStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    FAILED = "failed", "Failed"


class ReadinessLineStatus(models.TextChoices):
    SUPPORTED = "supported", "Supported"
    PARTIAL = "partial", "Partial"
    BLOCKED = "blocked", "Blocked"
    UNAVAILABLE = "unavailable", "Unavailable"
    UNTESTED = "untested", "Untested"
    STALE = "stale", "Stale"


ALK_V14_EVENT_SCHEMAS: dict[str, dict] = {
    AlkV14EventType.HEARTBEAT.value: {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://futureagi.com/schemas/harness/v1.4/events/heartbeat.json",
        "title": "AlkHeartbeatEventPayload",
        "type": "object",
        "additionalProperties": True,
        "required": ["active", "queued"],
        "properties": {
            "active": {
                "type": "array",
                "maxItems": 5000,
                "uniqueItems": True,
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                },
                "description": "Execution scenario_key values currently active in the guest.",
            },
            "queued": {
                "type": "integer",
                "minimum": 0,
                "description": "Number of trials still queued locally in the guest.",
            },
        },
    },
    AlkV14EventType.SCENARIO_TURN.value: {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://futureagi.com/schemas/harness/v1.4/events/scenario_turn.json",
        "title": "AlkScenarioTurnEventPayload",
        "type": "object",
        "additionalProperties": True,
        "required": [
            "scenario_key",
            "turn",
            "role",
            "participant",
            "start_ms",
            "end_ms",
            "text",
            "truncated",
            "interrupted",
            "tool_calls",
            "handoff",
        ],
        "properties": {
            "scenario_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 255,
                "description": "Trial execution_key matching the receipt's scenario_key.",
            },
            "turn": {
                "type": "integer",
                "minimum": 0,
                "description": "Zero-based monotonic turn index within the trial.",
            },
            "role": {
                "type": "string",
                "enum": list(LiveTurnRole.values),
                "description": "Speaker role for the turn.",
            },
            "participant": {
                "type": "string",
                "maxLength": 120,
                "description": "Display name or participant identifier (e.g. caller, agent, worker id).",
            },
            "start_ms": {
                "type": "integer",
                "minimum": 0,
                "description": "Monotonic offset in milliseconds from trial call start when the turn began.",
            },
            "end_ms": {
                "type": ["integer", "null"],
                "minimum": 0,
                "description": "Monotonic offset in milliseconds when the turn ended, or null if unknown.",
            },
            "text": {
                "type": "string",
                "maxLength": 4000,
                "description": "Redacted utterance or message text, capped at 4000 characters.",
            },
            "truncated": {
                "type": "boolean",
                "description": "True when text or any tool preview was truncated to stay within payload limits.",
            },
            "interrupted": {
                "type": "boolean",
                "description": "True when the utterance was interrupted by barge-in or caller cut-in.",
            },
            "tool_calls": {
                "type": "array",
                "maxItems": 100,
                "items": {
                    "type": "object",
                    "additionalProperties": True,
                    "required": [
                        "id",
                        "name",
                        "status",
                        "latency_ms",
                        "args_preview",
                        "result_preview",
                    ],
                    "properties": {
                        "id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 128,
                        },
                        "name": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 255,
                        },
                        "status": {
                            "type": "string",
                            "enum": list(LiveToolCallStatus.values),
                        },
                        "latency_ms": {
                            "type": ["integer", "null"],
                            "minimum": 0,
                        },
                        "args_preview": {
                            "type": "string",
                            "maxLength": 500,
                        },
                        "result_preview": {
                            "type": "string",
                            "maxLength": 500,
                        },
                    },
                },
                "description": "Inline tool calls associated with this turn (empty array when none).",
            },
            "handoff": {
                "type": ["object", "null"],
                "additionalProperties": True,
                "required": ["from", "to"],
                "properties": {
                    "from": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 120,
                    },
                    "to": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 120,
                    },
                },
                "description": "Participant handoff triggered during this turn, or null.",
            },
        },
    },
    AlkV14EventType.SCENARIO_GRADING.value: {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://futureagi.com/schemas/harness/v1.4/events/scenario_grading.json",
        "title": "AlkScenarioGradingEventPayload",
        "type": "object",
        "additionalProperties": True,
        "required": ["scenario_key"],
        "properties": {
            "scenario_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 255,
                "description": "Trial execution_key transitioning from active call to grading.",
            },
        },
    },
    AlkV14EventType.PROVIDER_PAUSED.value: {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://futureagi.com/schemas/harness/v1.4/events/provider_paused.json",
        "title": "AlkProviderPausedEventPayload",
        "type": "object",
        "additionalProperties": True,
        "required": ["provider", "status_code", "retry_after_s", "queued"],
        "properties": {
            "provider": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "Voice or agent provider returning throttle responses (e.g. vapi, retell).",
            },
            "status_code": {
                "type": "integer",
                "enum": [429, 503],
                "description": "HTTP status code returned by the provider.",
            },
            "retry_after_s": {
                "type": "integer",
                "minimum": 0,
                "maximum": 3600,
                "description": "Retry backoff in seconds derived from Retry-After or provider backoff policy.",
            },
            "queued": {
                "type": "integer",
                "minimum": 0,
                "description": "Number of queued calls held while the provider pause is active.",
            },
        },
    },
    AlkV14EventType.PROVIDER_RESUMED.value: {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://futureagi.com/schemas/harness/v1.4/events/provider_resumed.json",
        "title": "AlkProviderResumedEventPayload",
        "type": "object",
        "additionalProperties": True,
        "required": ["provider"],
        "properties": {
            "provider": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "Provider whose pause has cleared.",
            },
        },
    },
    AlkV14EventType.CALL_MONITOR.value: {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://futureagi.com/schemas/harness/v1.4/events/call_monitor.json",
        "title": "AlkCallMonitorEventPayload",
        "type": "object",
        "additionalProperties": True,
        "required": ["scenario_key", "provider", "expires_at"],
        "properties": {
            "scenario_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 255,
                "description": "Trial execution_key for the live monitored call.",
            },
            "provider": {
                "type": "string",
                "enum": list(CallMonitorProvider.values),
                "description": "Monitor provider (vapi for capability WebSocket passthrough, livekit for universal room subscribe).",
            },
            "listen_url": {
                "type": ["string", "null"],
                "format": "uri",
                "pattern": "^wss?://",
                "minLength": 1,
                "maxLength": 2048,
                "description": "Ephemeral capability WebSocket URL for Vapi live audio monitoring.",
            },
            "room_name": {
                "type": ["string", "null"],
                "minLength": 1,
                "maxLength": 255,
                "description": "LiveKit room name for universal subscribe-only live audio monitoring.",
            },
            "livekit_url": {
                "type": ["string", "null"],
                "format": "uri",
                "pattern": "^wss?://",
                "minLength": 1,
                "maxLength": 2048,
                "description": "LiveKit WebSocket server origin (ws:// or wss://) for universal live audio monitoring.",
            },
            "expires_at": {
                "type": ["string", "null"],
                "format": "date-time",
                "description": "RFC 3339 UTC timestamp when the listen monitor expires, or null if tied to call lifetime.",
            },
        },
        "oneOf": [
            {
                "required": ["listen_url"],
                "properties": {
                    "provider": {"const": CallMonitorProvider.VAPI.value},
                    "listen_url": {"type": "string"},
                    "room_name": {"type": "null"},
                    "livekit_url": {"type": "null"},
                },
            },
            {
                "required": ["room_name", "livekit_url"],
                "properties": {
                    "provider": {"const": CallMonitorProvider.LIVEKIT.value},
                    "room_name": {"type": "string"},
                    "livekit_url": {"type": "string"},
                    "listen_url": {"type": "null"},
                },
            },
        ],
    },
}

SENSITIVE_LISTEN_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "listenurl",
        "livekittoken",
        "livekitapikey",
        "livekitapisecret",
    }
)
