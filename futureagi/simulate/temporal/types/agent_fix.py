"""What AgentFixWorkflow and its activities pass each other. No Django imports: the
workflow imports this module, and so does simulate.services.agent_fix_sandbox."""

from dataclasses import dataclass
from enum import StrEnum


class Observation(StrEnum):
    """What the platform last saw of a fix and the engine working on it."""

    # The fix is held back by the running-fix caps; it has no sandbox yet.
    WAITING = "waiting"
    # The engine runs in its sandbox.
    RUNNING = "running"
    # The run reached its ending; nothing is left to do.
    ENDED = "ended"
    # The user asked the run to stop.
    STOPPING = "stopping"
    # The engine process exited or stopped reporting while the run still runs.
    ENGINE_GONE = "engine_gone"


class VariationsStep(StrEnum):
    """Where a fix's first step is, on a run with too few failing cases."""

    # The fix goes on to its engine: the step is over, or it never had one.
    DONE = "done"
    # Held back by the running-fix caps.
    WAITING = "waiting"
    # The environment's builder writes the variations.
    WRITING = "writing"
    # The base version runs on the failing cases and their variations.
    CHECKING = "checking"
    ENDED = "ended"
    STOPPING = "stopping"


@dataclass(frozen=True)
class AgentFixInput:
    fix_run_id: str
    # Segment counter for in-place continued Epochs; defaults to 0 for Temporal replay compatibility.
    segment: int = 0
    # Optional launch queue override; defaults to None (QUEUE_RUNNER) for Temporal replay compatibility.
    launch_task_queue: str | None = None


@dataclass(frozen=True)
class AgentFixIssueInput:
    job_id: str


@dataclass(frozen=True)
class AgentFixIssueLook:
    # True once the job launched its epoch or ended, and needs no more looks.
    done: bool


@dataclass(frozen=True)
class AgentFixIssueCloseInput:
    job_id: str
    code: str = ""
    message: str = ""


@dataclass(frozen=True)
class AgentFixVerifyInput:
    fix_run_id: str
    # True for stale re-check runs so the workflow runs the git-apply preparation activity
    # before starting check runs; defaults to False for replay compatibility.
    needs_recheck_prepare: bool = False


@dataclass(frozen=True)
class AgentFixVerifyLook:
    # True once the verify-change run scored its candidate or ended.
    done: bool


@dataclass(frozen=True)
class AgentFixLaunch:
    # RUNNING when an engine was started; otherwise why the run gets no sandbox.
    observation: Observation
    # The engine process in its sandbox, when one was started.
    command_id: str = ""
    # True when waiting on shared platform sandbox capacity rather than Epoch-internal caps.
    capacity_wait: bool = False


@dataclass(frozen=True)
class AgentFixWatchInput:
    fix_run_id: str
    command_id: str
    segment: int = 0


@dataclass(frozen=True)
class AgentFixWatch:
    observation: Observation


@dataclass(frozen=True)
class AgentFixEndedSignal:
    """Sent after a terminal AgentFixRun state commits so the workflow wakes immediately."""

    # Segment counter for in-place continued Epochs; stale signals for earlier
    # segments are ignored by newer workflow runs.
    segment: int = 0
    # Terminal AgentFixRun.State value that closed this segment.
    state: str = ""


@dataclass(frozen=True)
class AgentFixVariations:
    step: VariationsStep
    # While the step writes or checks: how long it may have taken by now, in minutes.
    minutes: int = 0


@dataclass(frozen=True)
class AgentFixCloseInput:
    fix_run_id: str
    # An AgentFixRun.State ending.
    state: str
    code: str = ""
    message: str = ""
    segment: int = 0


@dataclass(frozen=True)
class AgentFixOutput:
    fix_run_id: str
    observation: Observation
