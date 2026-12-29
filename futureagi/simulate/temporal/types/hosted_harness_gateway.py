from dataclasses import dataclass

DEFAULT_POLL_INTERVAL_SECONDS = 15.0
DEFAULT_STEADY_POLL_MAX_SECONDS = 60.0
MAX_POLL_INITIAL_SECONDS = 60.0
MAX_POLL_CAP_SECONDS = 300.0


@dataclass(frozen=True)
class HostedHarnessGatewayCheckpoint:
    """State between polls or certification waits. Attempt numbers and retry limits live on the job."""

    attempt_id: str | None = None
    backoff_seconds: float = 0.0
    cancel_requested: bool = False
    rate_limit_retries: int = 0
    pre_attempt_failures: int = 0
    poll_interval_seconds: float = 15.0
    quiet_polls: int = 0
    last_event_watermark: int = 0
    last_state: str = ""
    steady_poll_step: int = 0
    terminal_seen: bool = False
    terminal_poll_step: int = 0
    terminal_signaled: bool = False


@dataclass(frozen=True)
class HostedHarnessGatewayInput:
    job_id: str
    endpoint_base_url: str
    max_infrastructure_attempts: int
    initial_backoff_seconds: float
    max_backoff_seconds: float
    cycle_start: int | None = None  # Older workflow histories have no cycle fence.
    checkpoint: HostedHarnessGatewayCheckpoint | None = None
    supports_capacity_deferral: bool = False
    slot_id: str | None = None
    launch_task_queue: str | None = None
    poll_task_queue: str | None = None


@dataclass(frozen=True)
class HostedHarnessGatewayOutput:
    job_id: str
    state: str


@dataclass(frozen=True)
class HostedHarnessAttemptInput:
    attempt_id: str
    defer_offline_recovery: bool = False
    skip_offline_recovery: bool = False


@dataclass(frozen=True)
class HostedHarnessOfflineRecoveryInput:
    attempt_id: str
    max_entries: int | None = None


@dataclass(frozen=True)
class HostedHarnessOfflineRecoveryOutput:
    completed: bool
    has_more: bool = False


@dataclass(frozen=True)
class HostedHarnessLaunchOutput:
    attempt_id: str | None = None
    wait_seconds: float | None = None
    capacity_deferred: bool = False
    retry_after_seconds: float = 0.0


@dataclass(frozen=True)
class HostedHarnessSlotAcquireInput:
    job_id: str
    create_timeout_seconds: int = 300


@dataclass(frozen=True)
class HostedHarnessSlotAcquireOutput:
    admitted: bool
    slot_id: str | None = None
    canceled: bool = False
    settled: bool = False
    attempt_id: str | None = None
    retry_after_seconds: float = 0.0


@dataclass(frozen=True)
class HostedHarnessCancelWaitingInput:
    job_id: str
    reason: str = "user_canceled"


@dataclass(frozen=True)
class HostedHarnessLaunchRecoveryInput:
    job_id: str
    slot_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessLaunchFailureInput:
    job_id: str
    # The launch's own failure, when it named one; empty keeps the generic message.
    code: str = ""
    message: str = ""
    domain: str = ""
    # False for a refusal no retry changes, whose own words a person then reads.
    retryable: bool = True
    source_ref_kind: str = ""
    slot_id: str | None = None
    cycle_start: int | None = None


@dataclass(frozen=True)
class HostedHarnessLaunchRecoveryOutput:
    state: str
    attempt_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessPollOutput:
    done: bool
    state: str
    retryable: bool = False
    active: bool = True
    event_watermark: int = 0
    steady_state: bool = False
    terminal_pending: bool = False
    poll_initial_seconds: float | None = None
    poll_max_seconds: float | None = None
    needs_offline_recovery: bool = False


@dataclass
class DeferredHostedHarnessCancelInput:
    job_id: str
    reason: str = "user_canceled"
