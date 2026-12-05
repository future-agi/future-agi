from dataclasses import dataclass


@dataclass(frozen=True)
class HostedHarnessGatewayInput:
    job_id: str
    endpoint_base_url: str
    max_infrastructure_attempts: int
    initial_backoff_seconds: float
    max_backoff_seconds: float


@dataclass(frozen=True)
class HostedHarnessGatewayOutput:
    job_id: str
    state: str


@dataclass(frozen=True)
class HostedHarnessAttemptInput:
    attempt_id: str


@dataclass(frozen=True)
class HostedHarnessLaunchOutput:
    attempt_id: str


@dataclass(frozen=True)
class HostedHarnessLaunchFailureInput:
    job_id: str
    # The launch's own failure, when it named one; empty keeps the generic message.
    code: str = ""
    message: str = ""
    domain: str = ""
    # Whether the launch activity could retry automatically.
    retryable: bool = True
    source_ref_kind: str = ""


@dataclass(frozen=True)
class HostedHarnessLaunchRecoveryOutput:
    state: str
    attempt_id: str | None = None


@dataclass(frozen=True)
class HostedHarnessPollOutput:
    done: bool
    state: str
    retryable: bool = False
