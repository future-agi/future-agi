"""What AgentVersionWorkflow and its activities pass each other. No Django imports."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AgentVersionInput:
    version_id: str
    supports_capacity_wait: bool = False
    # When the reading first waited for capacity: an ISO-8601 string, so the data
    # converter needs nothing special. Carried on every turn so the reading keeps
    # its place in the queue instead of starting its wait over.
    first_wait_at: str | None = None
    # Set by a run that continued as new to cap its history: the steps before the
    # read are done and are not run again.
    resume_at_read: bool = False
    # Names the check the reading is billed under; carried across a continuation.
    check_id: str | None = None


@dataclass(frozen=True)
class AgentVersionStep:
    # done, skipped, waiting_for_capacity or failed.
    status: str
    code: str = ""
    message: str = ""
    retryable: bool = False
    retry_after_seconds: float = 0.0


@dataclass(frozen=True)
class AgentVersionFailure:
    version_id: str
    code: str
    message: str = ""
    retryable: bool = False


@dataclass(frozen=True)
class AgentVersionOutput:
    version_id: str
    status: str
