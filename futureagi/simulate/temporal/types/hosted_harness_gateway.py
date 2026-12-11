from dataclasses import dataclass

DEFAULT_POLL_INTERVAL_SECONDS = 15.0
DEFAULT_STEADY_POLL_MAX_SECONDS = 60.0
MAX_POLL_INITIAL_SECONDS = 60.0
MAX_POLL_CAP_SECONDS = 300.0


@dataclass(frozen=True)
class HostedHarnessGatewayCheckpoint:
    """State between polls or certification waits. Attempt numbers and retry limits live on the job."""

    attempt_id: str | None
    backoff_seconds: float
    cancel_requested: bool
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
    checkpoint: HostedHarnessGatewayCheckpoint | None = None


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
    steady_state: bool = False
    terminal_pending: bool = False
    poll_initial_seconds: float | None = None
    poll_max_seconds: float | None = None
