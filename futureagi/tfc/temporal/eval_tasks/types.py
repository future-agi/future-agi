"""Dataclasses shared by the eval-task activities and workflows.

Kept free of Django imports so ``workflows.py`` can import them inside the
Temporal sandbox.
"""

from dataclasses import dataclass, field

# How a workflow run ended (distinct from the EvalTask DB status enum).
WF_STATUS_COMPLETED = "completed"
WF_STATUS_PAUSED = "paused"


@dataclass
class EvalTaskWorkflowInput:
    """Input for the historical workflow (and its continue-as-new hops)."""

    task_id: str
    task_queue: str = "tasks_s"
    batch_size: int = 50
    max_concurrent: int = 10
    # Set on continue-as-new so the next run skips the one-time reconcile + reap.
    already_reconciled: bool = False
    # Carried across continue-as-new so the final output reports the lifetime
    # total drained, not just the last segment.
    processed: int = 0
    # Test/ops override; production relies on the server's CAN suggestion.
    continue_as_new_after_batches: int | None = None
    # Set by the starter when a describe, taken immediately before this start,
    # answered that no execution owned the task id. Deliberately NOT carried
    # across continue-as-new: by then this execution is itself the workflow
    # draining the task, so the evidence is stale. The historical workflow
    # skips the first reap on a CAN hop anyway (``already_reconciled``); a
    # finalize wait's reap on such a hop applies the blind floor.
    workflow_confirmed_stopped: bool = False
    # Seconds without a heartbeat after which an eval's attempt is given up
    # (its worker died) and retried; None keeps the default five minutes.
    # Instant eval sets a minute, since a person is watching the run.
    heartbeat_s: int | None = None
    # Bounded cache of entries given back once because their worker was lost.
    # Legacy hops honour these IDs; the recovery activity also caps retries
    # durably by the entry's attempts, including IDs omitted from this cache.
    lost_entry_ids: list[str] = field(default_factory=list)
    # The longest one attempt at one eval may take before it is given up and
    # retried; None keeps the default ceiling (``_RUN_ENTRY_TIMEOUT``). Instant
    # eval sets five minutes: its judge call stops at 90 s and each ClickHouse
    # read at 30 s, so an attempt still going after that has wedged, and a
    # person watching the run should see its last rows end as "couldn't
    # answer" within minutes, not after three half-hour attempts each.
    run_entry_timeout_s: int | None = None


@dataclass
class EvalTaskWorkflowOutput:
    task_id: str
    status: str
    processed: int


@dataclass
class ContinuousDrainState:
    """Input + continue-as-new checkpoint for the continuous workflow."""

    task_id: str
    task_queue: str = "tasks_s"
    batch_size: int = 50
    max_concurrent: int = 10
    poll_interval_seconds: int = 30
    processed: int = 0
    batches: int = 0
    continue_as_new_after_batches: int | None = None
    # See ``EvalTaskWorkflowInput.workflow_confirmed_stopped``. The continuous
    # workflow reaps once per execution, continue-as-new hops included, and
    # again after an idle poll that still finds undrained work; leaving this
    # out of the CAN state is what keeps the floor on those hops.
    workflow_confirmed_stopped: bool = False
    # See ``EvalTaskWorkflowInput.lost_entry_ids``.
    lost_entry_ids: list[str] = field(default_factory=list)
    # A DB outage during pause cleanup must not lose the known, unstarted IDs
    # or the pause signal when the deferred loop rolls its history over.
    pending_requeue_ids: list[str] = field(default_factory=list)
    pause_requested: bool = False


@dataclass
class ReconcileActivityInput:
    task_id: str


@dataclass
class CheckedReconcileInput(ReconcileActivityInput):
    # Missing on historical commands. Only a patched first pass sends True.
    require_running: bool = False


@dataclass
class ReconcileActivityOutput:
    task_id: str
    created: int
    requeued: int
    dropped: int
    inactive_status: str | None = None


@dataclass
class ClaimBatchInput:
    task_id: str
    n: int


@dataclass
class ClaimBatchOutput:
    entry_ids: list[str]


@dataclass
class RunEntryInput:
    entry_id: str


@dataclass
class RunEntryOutput:
    entry_id: str
    status: str


@dataclass
class ReapInput:
    task_id: str
    # Left at 600 deliberately: this value is a workflow input, so changing it
    # would change the payload of a command already recorded in the history of
    # every open execution. Whether 600 is honoured or raised to the floor is
    # decided activity-side, in ``_reap_sync`` via
    # ``tracer.services.eval_tasks.reaper.effective_stale_seconds``.
    older_than_seconds: int = 600
    max_attempts: int = 3
    # Carried from the workflow's own input: a describe taken just before this
    # execution started said nothing was draining the task. A new field with a
    # default, so an execution whose history predates it replays with False --
    # exactly the behaviour that history recorded.
    workflow_confirmed_stopped: bool = False
    # Set by a continuous run's periodic reap, taken between batches: this
    # execution is the only dispatcher for the task and has no activity in
    # flight, so the requested threshold applies as with a confirmed stop.
    # Defaulted, so older histories replay with False, and a worker that does
    # not know the field yet applies the floor.
    no_dispatch_in_flight: bool = False
    # Sent with ``no_dispatch_in_flight``: when this run started (workflow
    # time, ISO 8601). Only rows last stamped at or after it are this run's
    # own and get the requested threshold; older rows, which a previous
    # execution may have left with an activity still queued, keep the floor.
    # Without it ``no_dispatch_in_flight`` applies the floor to every row.
    own_claims_since: str | None = None


@dataclass
class CheckedReapInput(ReapInput):
    require_running: bool = False


@dataclass
class ReapOutput:
    requeued: int
    failed: int
    inactive_status: str | None = None


@dataclass
class TaskStateInput:
    task_id: str


@dataclass
class TaskStateOutput:
    task_id: str
    status: str
    active: bool
    has_undrained_work: bool


@dataclass
class RequeueEntriesInput:
    task_id: str
    entry_ids: list[str]


@dataclass
class RequeueEntriesOutput:
    requeued: int


@dataclass
class SetStatusInput:
    task_id: str
    status: str
    # Optional atomic guard: only change the row if it is currently this status
    # (so a concurrent pause/delete is never clobbered). None = unconditional.
    expected_status: str | None = None
    failure_reason: str | None = None


@dataclass
class SetStatusOutput:
    task_id: str
    changed: bool
    status: str
    first_reconcile_at: str | None = None


@dataclass
class FinalizeInput:
    task_id: str


@dataclass
class FinalizeOutput:
    task_id: str
    finalized: bool
    status: str


@dataclass
class WorkflowLabelsInput:
    task_id: str


@dataclass
class WorkflowLabelsOutput:
    """Values for the workflow's Search Attributes (org/project/run_type) and
    memo (the display-only context)."""

    org_id: str
    project_id: str
    run_type: str
    task_name: str
    project_name: str
    org_name: str
    config_summary: str


__all__ = [
    "WF_STATUS_COMPLETED",
    "WF_STATUS_PAUSED",
    "EvalTaskWorkflowInput",
    "EvalTaskWorkflowOutput",
    "ContinuousDrainState",
    "CheckedReconcileInput",
    "ReconcileActivityInput",
    "ReconcileActivityOutput",
    "ClaimBatchInput",
    "ClaimBatchOutput",
    "RunEntryInput",
    "RunEntryOutput",
    "CheckedReapInput",
    "ReapInput",
    "ReapOutput",
    "TaskStateInput",
    "TaskStateOutput",
    "RequeueEntriesInput",
    "RequeueEntriesOutput",
    "SetStatusInput",
    "SetStatusOutput",
    "FinalizeInput",
    "FinalizeOutput",
    "WorkflowLabelsInput",
    "WorkflowLabelsOutput",
]
