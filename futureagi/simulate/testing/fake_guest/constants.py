from __future__ import annotations

from enum import StrEnum


class GuestDriver(StrEnum):
    SANDBOX = "sandbox"
    FAKE = "fake"


class EventType(StrEnum):
    STAGE_CHANGED = "stage_changed"
    PARALLELISM_DEGRADED = "parallelism_degraded"
    BASELINE_FROZEN = "baseline_frozen"
    BASELINE_INPUTS_CHANGED = "baseline_inputs_changed"
    WORLD_UNHEALTHY = "world_unhealthy"
    SCENARIO_STARTED = "scenario_started"
    SCENARIO_RETRIED = "scenario_retried"
    CALL_CONNECTED = "call_connected"
    LOG = "log"
    TERMINAL = "terminal"
    HEARTBEAT = "heartbeat"
    SCENARIO_TURN = "scenario_turn"
    SCENARIO_GRADING = "scenario_grading"
    PROVIDER_PAUSED = "provider_paused"
    PROVIDER_RESUMED = "provider_resumed"
    CALL_MONITOR = "call_monitor"


class HarnessStage(StrEnum):
    QUEUED = "queued"
    ACQUIRING_SOURCE = "acquiring_source"
    UNDERSTANDING_AGENT = "understanding_agent"
    GENERATING_ENVIRONMENT = "generating_environment"
    BUILDING_ENVIRONMENT = "building_environment"
    VALIDATING_ENVIRONMENT = "validating_environment"
    GENERATING_DATA = "generating_data"
    GENERATING_SCENARIOS = "generating_scenarios"
    VALIDATING_SCENARIOS = "validating_scenarios"
    CONNECTING_AGENT = "connecting_agent"
    RUNNING = "running"
    GRADING = "grading"
    UPLOADING_ARTIFACTS = "uploading_artifacts"
    CLEANING_UP = "cleaning_up"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_STAGES = frozenset(
    {HarnessStage.COMPLETED, HarnessStage.FAILED, HarnessStage.CANCELED}
)


class ReceiptStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERRORED = "errored"
    SKIPPED = "skipped"


class FailureDomain(StrEnum):
    AGENT = "agent"
    SIMULATOR = "simulator"
    ENVIRONMENT = "environment"
    CONNECTIVITY = "connectivity"
    INFRASTRUCTURE = "infrastructure"
    GRADING = "grading"
    PLATFORM_SYNC = "platform_sync"
    ARTIFACT = "artifact"


class ArtifactKind(StrEnum):
    RECORDING_COMBINED = "recording_combined"
    RECORDING_STEREO = "recording_stereo"
    RECORDING_CUSTOMER = "recording_customer"
    RECORDING_ASSISTANT = "recording_assistant"
    TRANSCRIPT = "transcript"
    TOOL_TRACE = "tool_trace"
    WORLD_STATE = "world_state"
    RESULT = "result"
    BUILD = "build"
    TRACE = "trace"
    LOG = "log"
    OTHER = "other"


class TurnRole(StrEnum):
    CALLER = "caller"
    AGENT = "agent"
    WORKER = "worker"
    SYSTEM = "system"


class ToolCallStatus(StrEnum):
    PENDING = "pending"
    OK = "ok"
    ERROR = "error"


class LogLevel(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class CancelReason(StrEnum):
    USER_CANCELED = "user_canceled"
    TTL_EXCEEDED = "ttl_exceeded"


class StepAction(StrEnum):
    DELAY = "delay"
    EVENT = "event"
    TRIAL = "trial"
    TRIAL_GROUP = "trial_group"
    ARTIFACT = "artifact"
    RECEIPT = "receipt"
    REQUEST_CANCEL = "request_cancel"
    MANIFEST = "manifest"
    CLEANUP = "cleanup"


class CleanupOutcome(StrEnum):
    VERIFIED_ABSENT = "verified_absent"
    CLEANUP_FAILED = "cleanup_failed"
    SKIP = "skip"


class StopConfirmationOutcome(StrEnum):
    NONE = "none"
    SANDBOX_ABSENT = "sandbox_absent"
    PROVIDER_CALL_ENDED = "provider_call_ended"
    PROVIDER_CALL_OPEN = "provider_call_open"
    CLEANUP_FAILED = "cleanup_failed"


class Modality(StrEnum):
    VOICE = "voice"
    TEXT = "text"


class AgentConnector(StrEnum):
    VAPI = "vapi"
    RETELL = "retell"
    LIVEKIT = "livekit"
    PHONE = "phone"
    MCP_CLIENT = "mcp_client"
    HOSTED_AGENT = "hosted_agent"
    RETELL_CHAT = "retell_chat"
    AUTO = "auto"


class SourceKind(StrEnum):
    GITHUB = "github"
    ARCHIVE = "archive"
    REMOTE = "remote"
    PROVIDER = "provider"


class SubGoalVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    NOT_APPLICABLE = "not_applicable"
    INCONCLUSIVE = "inconclusive"
    UNMEASURED = "unmeasured"


class EvaluationKind(StrEnum):
    METRIC = "metric"
    CHECKPOINT = "checkpoint"


class TargetProvider(StrEnum):
    VAPI = "vapi"
    RETELL = "retell"
    LIVEKIT = "livekit"


class ExpectedJobState(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    CLEANING_UP = "cleaning_up"


class ExpectedCancelStatus(StrEnum):
    REQUESTED = "requested"
    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"
    CLEANUP_FAILED = "cleanup_failed"


EVENT_SCHEMA_VERSION = "futureagi.harness-event.v1"
RESULT_SCHEMA_VERSION = "futureagi.harness-result.v1"
MANIFEST_SCHEMA_VERSION = "futureagi.harness-manifest.v1"

ATTEMPT_API_PREFIX = "/simulate/api/harness/attempts"

MAX_EVENT_BATCH_SIZE = 100
MAX_EVENT_PAYLOAD_BYTES = 32 * 1024
MAX_TURN_TEXT_CHARS = 4000
MAX_TOOL_PREVIEW_CHARS = 500
MAX_PARTICIPANT_CHARS = 120
ALLOWED_FAKE_GUEST_ENV_TYPES = frozenset({"local", "test"})
REQUIRED_COMPLETE_MANIFEST_KINDS = frozenset(
    {ArtifactKind.BUILD, ArtifactKind.RESULT, ArtifactKind.LOG}
)
