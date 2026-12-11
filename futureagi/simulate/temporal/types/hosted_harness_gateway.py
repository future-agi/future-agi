from dataclasses import dataclass


@dataclass(frozen=True)
class HostedHarnessGatewayCheckpoint:
    """State between polls or certification waits. Attempt numbers and retry limits live on the job."""

    attempt_id: str | None = None
    backoff_seconds: float = 0.0
    cancel_requested: bool = False
    rate_limit_retries: int = 0
    pre_attempt_failures: int = 0


@dataclass(frozen=True)
class HostedHarnessGatewayInput:
    job_id: str
    endpoint_base_url: str
    max_infrastructure_attempts: int
    initial_backoff_seconds: float
    max_backoff_seconds: float
    checkpoint: HostedHarnessGatewayCheckpoint | None = None
    supports_capacity_deferral: bool = False
    slot_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessGatewayOutput:
    job_id: str
    state: str


@dataclass(frozen=True)
class HostedHarnessAttemptInput:
    attempt_id: str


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
    slot_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessLaunchRecoveryOutput:
    state: str
    attempt_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessPollOutput:
    done: bool
    state: str
    retryable: bool = False
