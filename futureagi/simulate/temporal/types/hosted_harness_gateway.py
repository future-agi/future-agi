from dataclasses import dataclass


@dataclass(frozen=True)
class HostedHarnessGatewayCheckpoint:
    """State between polls or certification waits. Attempt numbers and retry limits live on the job."""

    attempt_id: str | None
    backoff_seconds: float
    cancel_requested: bool


@dataclass(frozen=True)
class HostedHarnessGatewayInput:
    job_id: str
    endpoint_base_url: str
    max_infrastructure_attempts: int
    initial_backoff_seconds: float
    max_backoff_seconds: float
    checkpoint: HostedHarnessGatewayCheckpoint | None = None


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


@dataclass(frozen=True)
class HostedHarnessLaunchFailureInput:
    job_id: str
    # The launch's own failure, when it named one; empty keeps the generic message.
    code: str = ""
    message: str = ""
    domain: str = ""
    # False for a refusal no retry changes, whose own words a person then reads.
    retryable: bool = True


@dataclass(frozen=True)
class HostedHarnessLaunchRecoveryOutput:
    state: str
    attempt_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessPollOutput:
    done: bool
    state: str
    retryable: bool = False
    needs_offline_recovery: bool = False
