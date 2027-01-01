from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.fields.json import KeyTextTransform

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models.harness_scenario_batches import ScenarioSource
from simulate.models.harness_versioning import TaskSplit
from tfc.utils.base_model import BaseModel

# Ceiling on one hosted run; enforced by the DB constraint below and reused by request validation.
MAX_SCENARIOS_PER_JOB = 5000
# A run's seed is drawn from 63 bits, so it always fits the signed BigInteger column; request validation reuses it.
SEED_BITS = 63
MAX_SEED = 2**SEED_BITS - 1


class HostedHarnessJob(BaseModel):
    class State(models.TextChoices):
        RECEIVED = "received", "Received"
        QUEUED = "queued", "Queued"
        WAITING_FOR_CAPACITY = "waiting_for_capacity", "Waiting for capacity"
        ADMITTED = "admitted", "Admitted"
        PROVISIONING = "provisioning", "Provisioning"
        RUNNING = "running", "Running"
        FINALIZING = "finalizing", "Finalizing"
        CLEANING_UP = "cleaning_up", "Cleaning up"
        RETRY_WAIT = "retry_wait", "Retry wait"
        # A copy whose design paused on an unanswered question: its workspace is kept, and
        # Continue starts it again from there. Not terminal, and no sandbox is running.
        PARKED = "parked", "Parked"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    class CancelConfirmation(models.TextChoices):
        SANDBOX_ABSENT = "sandbox_absent", "Sandbox absent"
        PROVIDER_CALL_ENDED = "provider_call_ended", "Provider call ended"
        CLEANUP_FAILED = "cleanup_failed", "Cleanup failed"
        PROVIDER_CALL_OPEN = "provider_call_open", "Provider call still open"
        PROVIDER_UNCHECKED = "provider_unchecked", "Provider calls not checked"
        UNCHECKED_NO_KEY = "unchecked_no_key", "Not checked: no provider key"
        UNCHECKED_KEY_REJECTED = (
            "unchecked_key_rejected",
            "Not checked: provider rejected the key",
        )
        UNCHECKED_NO_TARGET = "unchecked_no_target", "Not checked: no provider agent ID"
        UNCHECKED_NO_CALLS = "unchecked_no_calls", "Not checked: no calls listed"
        UNCHECKED_TOO_MANY_CALLS = (
            "unchecked_too_many_calls",
            "Not checked: more calls than one page",
        )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="hosted_harness_jobs"
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="hosted_harness_jobs",
        null=True,
        blank=True,
    )
    environment = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="simulation_runs",
        null=True,
        blank=True,
        help_text="Authored environment reused by this simulation-only job",
    )
    run_id = models.UUIDField(unique=True)
    # The name a person gave this environment, which outranks every value
    # derived from the submitted request. Empty means nobody has renamed it, so
    # the derived name still applies.
    name = models.CharField(max_length=255, blank=True, default="")
    idempotency_key = models.CharField(max_length=255)
    request_digest = models.CharField(max_length=71)
    schema_version = models.CharField(max_length=64)
    payload = models.JSONField()
    state = models.CharField(
        max_length=32, choices=State.choices, default=State.RECEIVED
    )
    current_stage = models.CharField(max_length=64, default="queued")
    current_attempt_number = models.PositiveIntegerField(default=0)
    credentials_revoked_through = models.PositiveIntegerField(
        default=0, db_default=0, editable=False
    )
    seed = models.BigIntegerField()
    scenario_count = models.PositiveSmallIntegerField()
    completed_count = models.PositiveSmallIntegerField(default=0)
    failed_count = models.PositiveSmallIntegerField(default=0)
    artifact_level = models.CharField(max_length=32)
    max_artifact_bytes = models.BigIntegerField()
    uploaded_artifact_bytes = models.BigIntegerField(default=0)
    deadline_at = models.DateTimeField()
    cancel_requested_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=32, null=True, blank=True)
    cancel_confirmed_at = models.DateTimeField(null=True, blank=True)
    # db_default too: a build from before this column submits jobs without it.
    cancel_confirmed_by = models.CharField(
        max_length=32,
        choices=CancelConfirmation.choices,
        blank=True,
        default="",
        db_default="",
    )
    terminal_at = models.DateTimeField(null=True, blank=True)
    content_updated_at = models.DateTimeField(null=True, blank=True)
    failure = models.JSONField(null=True, blank=True)
    # Secret-safe presentation snapshots produced as each ALK authoring stage
    # completes.  Keep these separate from the submitted payload: the payload is
    # forwarded to the hosted guest, while these values exist only for the live UI.
    stage_outputs = models.JSONField(default=list, blank=True)
    bundle_digest = models.CharField(max_length=71, null=True, blank=True)
    run_test = models.ForeignKey(
        "simulate.RunTest",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hosted_harness_jobs",
    )
    test_execution = models.OneToOneField(
        "simulate.TestExecution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hosted_harness_job",
    )
    # Defaults on an environment job; frozen pins on a run job.
    agent_version = models.ForeignKey(
        "simulate.AgentVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # The side row a build recorded and was built from, and the digest of the agent
    # settings it was built with: only this job reads that row's values. Set by the
    # creation alone, never by a caller, and never copied to another job. No database
    # foreign key, which would scan the table under its lock when added, and nothing
    # done on a row's delete, which would scan this unindexed column: an id left
    # dangling matches no live row, so its job reads nothing.
    recorded_build_runtime = models.ForeignKey(
        "simulate.HarnessAgentVersionRuntime",
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    recorded_build_digest = models.CharField(max_length=71, null=True, blank=True)
    environment_version = models.ForeignKey(
        "simulate.HarnessEnvironmentVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    suite_version = models.ForeignKey(
        "simulate.HarnessSuiteVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # The split a run job ran and the locked version it ran it under; both null for
    # the scenarios selected. A relock of the same versions is another locked version,
    # so the run names its own rather than the one its versions match.
    split = models.CharField(
        max_length=8, choices=TaskSplit.choices, null=True, blank=True
    )
    # RESTRICT, like the locked version's own version pins: a locked version a run
    # scored is never deleted while the run exists. Django enforces it: a database
    # foreign key would scan this table under its lock when added. Indexed by
    # idx_hjob_locked_version, which builds concurrently.
    locked_version = models.ForeignKey(
        "simulate.HarnessLockedVersion",
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )
    assembled_bundle = models.ForeignKey(
        "simulate.HarnessAssembledBundle",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Set on a Run that a "Fix my agent" run started to check a candidate; such Runs are
    # kept out of the environment's run history.
    fix_run = models.ForeignKey(
        "simulate.AgentFixRun",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="check_runs",
    )
    # The name the engine gave a check run ("baseline", "c2-target"); empty on other Runs.
    fix_label = models.CharField(max_length=64, blank=True, default="")
    # Set on a Run that verifies one agent version on its environment's held-back cases;
    # such Runs are kept out of every user-facing read, like a fix's check runs. A
    # nullable link, not a flag, so the read filter holds across outer joins.
    verify_of = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="verify_runs",
        db_index=False,
    )
    # List-rate spend in US dollars once sealed: simulation + AI credits for a fix's
    # check run, and simulation dimensions only for an ordinary run.
    fix_cost_usd = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    # A run's capability report as it was computed when the run was created, kept so the run's view never moves.
    capability_snapshot = models.JSONField(null=True, blank=True)
    # Platform eval spend in US dollars for this run, accrued as each eval bills.
    # db_default too: a build from before this column inserts jobs without it.
    fix_eval_cost_usd = models.DecimalField(
        max_digits=10, decimal_places=4, default=0, db_default=0
    )
    # Per-run credit limit at list rates; null means no limit.
    max_credits = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    credit_unit_migrated = models.BooleanField(
        default=True,
        db_default=False,
        help_text="True once max_credits is stored in $1.00 dollar-credit units (OME-1975).",
    )
    # First time the usage gate refused a call for this run's credit limit;
    # cleared when the limit is raised and the run continues.
    limit_reached_at = models.DateTimeField(null=True, blank=True)
    # Set once every attempt is sealed and grading has settled; reset to null
    # when a new attempt starts.
    cost_final_at = models.DateTimeField(null=True, blank=True)
    # Total list-rate spend in US dollars locked when cost_final_at was set;
    # later usage moves fix_cost_usd or fix_eval_cost_usd past it and stamps cost_adjusted_at.
    final_usd = models.DecimalField(
        max_digits=10, decimal_places=4, null=True, blank=True
    )
    # Latest time late usage updated a run's cost after cost_final_at was set;
    # reset to null when a new attempt starts.
    cost_adjusted_at = models.DateTimeField(null=True, blank=True)
    # Set on a check run a retry read again from the failed fix it retries: the retry's
    # winner grades it, so its evals count against the retry's limit. Null: its own fix's.
    graded_for = models.ForeignKey(
        "simulate.AgentFixRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="adopted_check_runs",
    )
    # When a fix's winner started grading this check run: its claim. The claiming fix pays
    # for the run's evals and keeps its read. A later outside attempt that reads the run
    # again reads that grading, and its winner tops up any finished call that still lacks
    # a verdict (runs_lacking_verdicts). Whether grading finished is never stored here.
    graded_at = models.DateTimeField(null=True, blank=True)
    # Monotonic platform-assigned counter across attempts for contiguous live-view event cursors.
    # db_default too: older containers during rolling deploys insert jobs without this column.
    live_event_seq = models.BigIntegerField(default=0, db_default=0)
    run_group = models.ForeignKey(
        "simulate.SimulationRunGroup",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="jobs",
        db_constraint=False,
        db_index=False,
    )
    run_group_position = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        db_table = "simulate_hosted_harness_job"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="uniq_harness_job_org_idempotency",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    scenario_count__gte=1, scenario_count__lte=MAX_SCENARIOS_PER_JOB
                ),
                name="harness_job_scenario_count_1_5000",
            ),
            # One live or completed verify per agent version: a second one would be a
            # second look. One that failed or was canceled may be followed by another.
            models.UniqueConstraint(
                fields=["verify_of", "agent_version"],
                condition=models.Q(verify_of__isnull=False)
                & ~models.Q(state__in=["failed", "canceled"]),
                name="uniq_harness_verify_agent_version",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "state"], name="idx_hjob_org_state"),
            models.Index(
                fields=["organization", "workspace", "state"],
                name="idx_hjob_org_ws_state",
            ),
            models.Index(
                fields=["state", "deadline_at"], name="idx_hjob_state_deadline"
            ),
            models.Index(fields=["locked_version"], name="idx_hjob_locked_version"),
            models.Index(
                fields=["run_group"],
                condition=models.Q(run_group__isnull=False),
                name="idx_hjob_run_group",
            ),
        ]


class HostedHarnessAttempt(BaseModel):
    class State(models.TextChoices):
        REGISTERED = "registered", "Registered"
        PROVISIONING = "provisioning", "Provisioning"
        RUNNING = "running", "Running"
        FINALIZING = "finalizing", "Finalizing"
        CLEANING_UP = "cleaning_up", "Cleaning up"
        SUPERSEDED = "superseded", "Superseded"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob, on_delete=models.CASCADE, related_name="attempts"
    )
    attempt_number = models.PositiveIntegerField()
    token_hash = models.CharField(max_length=64)
    fence_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    state = models.CharField(
        max_length=32, choices=State.choices, default=State.REGISTERED
    )
    event_watermark = models.PositiveBigIntegerField(default=0)
    gap_started_at = models.DateTimeField(null=True, blank=True)
    released_event_gaps = models.JSONField(default=list)
    # Attempt-level parallelism degrade projection (C4 §6, decision D26). Written
    # only when an accepted ``parallelism_degraded`` event is stored for the first
    # time (min-monotone effective, append-if-absent reason). ``None`` effective
    # means "no degrade yet" and the serializer falls back to the requested value.
    # A new attempt row starts cleared, so attempt N never inherits attempt N-1's
    # degrade state.
    effective_parallelism = models.PositiveSmallIntegerField(null=True, blank=True)
    degrade_reasons = models.JSONField(default=list)
    terminal_stage = models.CharField(max_length=16, null=True, blank=True)
    terminal_reason = models.CharField(max_length=32, null=True, blank=True)
    terminal_failure = models.JSONField(null=True, blank=True)
    failure_attribution = models.CharField(
        max_length=24,
        choices=[
            ("outside_scope", "Outside scope"),
            ("user_actionable", "User actionable"),
            ("platform_internal", "Platform internal"),
        ],
        null=True,
        blank=True,
    )
    failure_signature = models.CharField(
        max_length=16, null=True, blank=True, db_index=True
    )
    incident_ref = models.CharField(max_length=12, null=True, blank=True, unique=True)
    terminal_event_received = models.BooleanField(default=False)
    manifest_acked = models.BooleanField(default=False)
    provider_ref = models.CharField(max_length=255, null=True, blank=True)
    snapshot_name = models.CharField(max_length=255, null=True, blank=True)
    snapshot_digest = models.CharField(max_length=71, null=True, blank=True)
    source_digest = models.CharField(max_length=71, null=True, blank=True)
    bundle_digest = models.CharField(max_length=71, null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    last_guest_event_at = models.DateTimeField(null=True, blank=True)
    diagnostics_object_key = models.CharField(max_length=1024, null=True, blank=True)
    diagnostics_sha256 = models.CharField(max_length=64, null=True, blank=True)
    diagnostics_size = models.BigIntegerField(null=True, blank=True)
    diagnostics_captured_at = models.DateTimeField(null=True, blank=True)
    diagnostics_final = models.BooleanField(null=True, blank=True)
    diagnostics_error = models.CharField(max_length=500, null=True, blank=True)
    cleanup_verified_at = models.DateTimeField(null=True, blank=True)
    usage_report = models.JSONField(null=True, blank=True)
    authoring_usage_report = models.JSONField(null=True, blank=True)
    sandbox_runtime = models.JSONField(default=dict, blank=True)
    receipt_history = models.JSONField(default=dict, blank=True)
    # Bytes this attempt stored; the artifact budget is per attempt. db_default: old builds insert attempts without it.
    uploaded_artifact_bytes = models.BigIntegerField(default=0, db_default=0)

    class Meta:
        db_table = "simulate_hosted_harness_attempt"
        constraints = [
            models.UniqueConstraint(
                fields=["job", "attempt_number"], name="uniq_harness_attempt_number"
            )
        ]
        indexes = [
            models.Index(fields=["job", "state"], name="idx_hattempt_job_state"),
            models.Index(fields=["state", "expires_at"], name="idx_hattempt_expiry"),
        ]


class HostedHarnessScenario(BaseModel):
    # Set only on the unsaved rows a draft lists, never stored: draft overlay metadata.
    draft_change: str | None
    draft_sources: list[Any]
    draft_must_pass: bool
    draft_negative_controls: list[dict[str, Any]]
    draft_behavioural_change: bool
    draft_sources_changed: bool

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob,
        on_delete=models.CASCADE,
        related_name="scenario_registrations",
    )
    scenario_key = models.CharField(max_length=255)
    scenario = models.ForeignKey(
        "simulate.Scenarios",
        on_delete=models.CASCADE,
        related_name="hosted_registrations",
        # Set only when a call is prepared; authored rows exist before that.
        null=True,
        blank=True,
    )
    dataset_row = models.ForeignKey(
        "model_hub.Row",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hosted_registrations",
        help_text=(
            "The exact row represented by this hosted scenario key. Multiple "
            "registrations can share one dataset-backed scenario."
        ),
    )
    call_execution = models.OneToOneField(
        "simulate.CallExecution",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hosted_registration",
    )
    # The authored scenario, stored as columns so the suite can be queried.
    number = models.PositiveIntegerField(null=True, blank=True)
    name = models.CharField(max_length=255, blank=True, default="")
    instruction = models.TextField(blank=True, default="")
    use_case = models.CharField(max_length=255, blank=True, default="")
    branch = models.TextField(blank=True, default="")
    tests = models.TextField(blank=True, default="")
    folder = models.CharField(max_length=512, blank=True, default="")
    persona = models.JSONField(null=True, blank=True)
    coverage = models.JSONField(null=True, blank=True)
    sub_goals = models.JSONField(null=True, blank=True)
    actors = models.JSONField(null=True, blank=True)
    # The scenario's test conditions: the faults the world gives the agent's calls in it.
    faults = models.JSONField(null=True, blank=True)
    keywords = models.JSONField(null=True, blank=True)
    background_noise = models.CharField(max_length=64, blank=True, default="")
    max_turns = models.PositiveIntegerField(null=True, blank=True)
    surface_kind = models.CharField(
        max_length=16, blank=True, default="", db_default="", db_index=True
    )
    surface_task = models.JSONField(null=True, blank=True)
    # Archived: out of future selection, identity, runs and evidence kept; restore puts it back.
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    archive_reason = models.CharField(
        max_length=255, blank=True, default="", db_default=""
    )
    reviewed_source_locations = models.JSONField(null=True, editable=False)
    archived_content = models.JSONField(null=True, blank=True)
    # The document's sources, plus each file source's stored resolution and matched digest.
    sources = models.JSONField(null=True, blank=True)
    batch = models.ForeignKey(
        "simulate.HarnessScenarioBatch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scenarios",
        db_index=False,
    )
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_index=False,
    )
    added_at = models.DateTimeField(null=True, blank=True)
    provenance_source = models.CharField(
        max_length=24,
        choices=ScenarioSource.choices,
        blank=True,
        default="",
        db_default="",
    )

    class Meta:
        db_table = "simulate_hosted_harness_scenario"
        constraints = [
            models.UniqueConstraint(
                fields=["job", "scenario_key"], name="uniq_harness_scenario_key"
            )
        ]
        indexes = [
            models.Index(fields=["job", "number"], name="idx_harness_scenario_order"),
            models.Index(
                fields=["job", "archived_at"], name="idx_harness_scenario_archived"
            ),
            models.Index(fields=["batch"], name="idx_hscenario_batch"),
            GinIndex(fields=["persona"], name="idx_harness_scenario_persona"),
            GinIndex(fields=["coverage"], name="idx_harness_scenario_coverage"),
            GinIndex(fields=["keywords"], name="idx_harness_scenario_keywords"),
        ]


class HostedHarnessExecution(BaseModel):
    """One immutable scenario/trial allocation inside a submitted Run."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob,
        on_delete=models.CASCADE,
        related_name="scenario_executions",
    )
    source_scenario = models.ForeignKey(
        HostedHarnessScenario,
        on_delete=models.PROTECT,
        related_name="executions",
    )
    execution_key = models.CharField(max_length=255)
    trial_index = models.PositiveSmallIntegerField()
    call_execution = models.OneToOneField(
        "simulate.CallExecution",
        on_delete=models.CASCADE,
        related_name="hosted_harness_execution",
    )

    class Meta:
        db_table = "simulate_hosted_harness_execution"
        constraints = [
            models.UniqueConstraint(
                fields=["job", "execution_key"],
                name="uniq_harness_job_execution_key",
            ),
            models.UniqueConstraint(
                fields=["job", "source_scenario", "trial_index"],
                name="uniq_harness_job_scenario_trial",
            ),
        ]


class HostedHarnessEvent(BaseModel):
    event_id = models.CharField(primary_key=True, max_length=64)
    attempt = models.ForeignKey(
        HostedHarnessAttempt, on_delete=models.CASCADE, related_name="events"
    )
    sequence = models.PositiveBigIntegerField()
    live_seq = models.BigIntegerField(null=True, blank=True)
    stage = models.CharField(max_length=64)
    event_type = models.CharField(max_length=64)
    payload = models.JSONField(null=True, blank=True)
    digest = models.CharField(max_length=71)
    emitted_at = models.DateTimeField()
    accepted = models.BooleanField(default=True)
    rejection_code = models.CharField(max_length=64, null=True, blank=True)
    rejection_message = models.CharField(max_length=500, null=True, blank=True)

    class Meta:
        db_table = "simulate_hosted_harness_event"
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "sequence"], name="uniq_harness_event_sequence"
            )
        ]
        indexes = [
            models.Index(fields=["attempt", "sequence"], name="idx_hevent_attempt_seq"),
            models.Index(
                fields=["attempt", "live_seq"],
                condition=models.Q(live_seq__isnull=False),
                name="idx_hevent_attempt_live_seq",
            ),
            models.Index(
                models.F("attempt"),
                KeyTextTransform("scenario_key", "payload"),
                models.F("live_seq"),
                condition=models.Q(live_seq__isnull=False),
                name="idx_hevent_attempt_scen_lseq",
            ),
            models.Index(
                fields=["created_at", "event_id"],
                condition=models.Q(event_type__in=("heartbeat", "scenario_turn")),
                name="idx_hevent_prunable_created",
            ),
        ]


class HostedHarnessArtifact(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob, on_delete=models.CASCADE, related_name="artifacts"
    )
    sha256 = models.CharField(max_length=64)
    kind = models.CharField(max_length=32)
    size = models.BigIntegerField()
    content_type = models.CharField(max_length=255)
    object_key = models.CharField(max_length=1024)
    scenario_key = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        db_table = "simulate_hosted_harness_artifact"
        constraints = [
            models.UniqueConstraint(
                fields=["job", "sha256"], name="uniq_harness_job_artifact"
            )
        ]


class HostedHarnessReceipt(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob, on_delete=models.CASCADE, related_name="result_receipts"
    )
    attempt = models.ForeignKey(
        HostedHarnessAttempt, on_delete=models.CASCADE, related_name="result_receipts"
    )
    scenario = models.ForeignKey(
        HostedHarnessScenario, on_delete=models.CASCADE, related_name="receipts"
    )
    execution = models.OneToOneField(
        HostedHarnessExecution,
        on_delete=models.CASCADE,
        related_name="receipt",
        null=True,
        blank=True,
    )
    attempt_number = models.PositiveIntegerField()
    digest = models.CharField(max_length=71)
    status = models.CharField(max_length=16)
    body = models.JSONField()

    class Meta:
        db_table = "simulate_hosted_harness_receipt"
        constraints = [
            models.UniqueConstraint(
                fields=["job", "execution"],
                condition=models.Q(execution__isnull=False),
                name="uniq_harness_job_execution_receipt",
            ),
            models.UniqueConstraint(
                fields=["job", "scenario"],
                condition=models.Q(execution__isnull=True),
                name="uniq_harness_legacy_scenario_receipt",
            ),
        ]


class HostedHarnessManifest(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.ForeignKey(
        HostedHarnessAttempt, on_delete=models.CASCADE, related_name="manifests"
    )
    digest = models.CharField(max_length=71)
    complete = models.BooleanField()
    body = models.JSONField()

    class Meta:
        db_table = "simulate_hosted_harness_manifest"
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "digest"], name="uniq_harness_attempt_manifest"
            )
        ]


class HostedHarnessCleanupReceipt(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.OneToOneField(
        HostedHarnessAttempt, on_delete=models.CASCADE, related_name="cleanup_receipt"
    )
    provider_ref = models.CharField(max_length=255)
    verified_absent = models.BooleanField()
    details = models.JSONField(default=dict)

    class Meta:
        db_table = "simulate_hosted_harness_cleanup_receipt"


class HostedHarnessSecret(BaseModel):
    """Tenant-scoped encrypted value addressed by a platform-vault SecretRef."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="hosted_harness_secrets"
    )
    name = models.CharField(max_length=255)
    version = models.CharField(max_length=255, default="1")
    encrypted_value = models.TextField()

    class Meta:
        db_table = "simulate_hosted_harness_secret"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name", "version"],
                name="uniq_harness_secret_version",
            )
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        from agentcc.services.credential_manager import mark_loaded_ciphertexts

        instance = super().from_db(db, field_names, values)
        mark_loaded_ciphertexts(instance, field_names, ("encrypted_value",))
        return instance

    def save(self, *args, **kwargs):
        from agentcc.services.credential_manager import save_with_encrypted_fields

        save_with_encrypted_fields(
            self, ("encrypted_value",), super().save, args, kwargs
        )

    def get_value(self) -> str:
        from agentcc.services.credential_manager import decrypt_token

        return decrypt_token(self.encrypted_value)


class HostedHarnessStageOutput(BaseModel):
    """Persisted authoritative snapshot from a verified bundle.

    Created at job admission/launch from the pre-authored bundle so the read
    DTO always has contract/environment/scenarios data without parsing mutable
    files at read time.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob,
        on_delete=models.CASCADE,
        related_name="normalized_stage_outputs",
    )
    title = models.CharField(max_length=255)
    summary = models.CharField(max_length=1024, default="")
    kind = models.CharField(max_length=64)
    data = models.JSONField()

    class Meta:
        db_table = "simulate_hosted_harness_stage_output"
        indexes = [
            models.Index(fields=["job", "kind"], name="idx_hstageout_job_kind"),
        ]


class HostedHarnessConversation(BaseModel):
    class State(models.TextChoices):
        COLD = "cold", "Cold"
        STARTING = "starting", "Starting"
        HYDRATING = "hydrating", "Hydrating"
        WARM_IDLE = "warm_idle", "Warm idle"
        RESPONDING = "responding", "Responding"
        WAITING_FOR_USER = "waiting_for_user", "Waiting for user"
        DEGRADED = "degraded", "Degraded"
        RETIRED = "retired", "Retired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.OneToOneField(
        HostedHarnessJob,
        on_delete=models.CASCADE,
        related_name="conversation",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="hosted_harness_conversations",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="hosted_harness_conversations",
        null=True,
        blank=True,
    )
    state = models.CharField(max_length=32, choices=State.choices, default=State.COLD)
    current_stage = models.CharField(max_length=32, default="reception")
    next_message_sequence = models.PositiveBigIntegerField(default=1)
    next_event_sequence = models.PositiveBigIntegerField(default=1)
    command_acked_through = models.PositiveBigIntegerField(default=0)
    event_acked_through = models.PositiveBigIntegerField(default=0)
    active_invocation_id = models.CharField(max_length=255, null=True, blank=True)
    blocking_input = models.JSONField(null=True, blank=True)
    policy_hash = models.CharField(max_length=64, default="")
    latest_workspace_digest = models.CharField(max_length=71, null=True, blank=True)
    latest_scenario_count = models.PositiveIntegerField(null=True, blank=True)
    latest_workspace_object_key = models.CharField(
        max_length=1024, null=True, blank=True
    )
    last_activity_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "simulate_hosted_harness_conversation"
        indexes = [
            models.Index(fields=["organization", "state"], name="idx_hconv_org_state"),
            models.Index(
                fields=["state", "last_activity_at"], name="idx_hconv_state_seen"
            ),
        ]


class HostedHarnessConversationMessage(BaseModel):
    class Role(models.TextChoices):
        USER = "user", "User"
        ASSISTANT = "assistant", "Assistant"
        SYSTEM = "system", "System"

    class Kind(models.TextChoices):
        MESSAGE = "message", "Message"
        QUESTION = "question", "Question"
        CONFIRMATION = "confirmation", "Confirmation"
        STATUS = "status", "Status"

    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        DELIVERED = "delivered", "Delivered"
        STREAMING = "streaming", "Streaming"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        HostedHarnessConversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    client_request_id = models.CharField(max_length=128, null=True, blank=True)
    sequence = models.PositiveBigIntegerField()
    role = models.CharField(max_length=16, choices=Role.choices)
    kind = models.CharField(max_length=24, choices=Kind.choices, default=Kind.MESSAGE)
    state = models.CharField(max_length=16, choices=State.choices, default=State.QUEUED)
    stage = models.CharField(max_length=32, default="")
    content = models.TextField(default="")
    payload = models.JSONField(default=dict)
    invocation_id = models.CharField(max_length=255, null=True, blank=True)
    function_call_id = models.CharField(max_length=255, null=True, blank=True)
    reply_to = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "simulate_hosted_harness_conversation_message"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "sequence"],
                name="uniq_hconv_message_sequence",
            ),
            models.UniqueConstraint(
                fields=["conversation", "client_request_id"],
                condition=models.Q(client_request_id__isnull=False),
                name="uniq_hconv_client_request",
            ),
        ]
        indexes = [
            models.Index(
                fields=["conversation", "sequence"], name="idx_hconv_msg_sequence"
            ),
            models.Index(fields=["conversation", "state"], name="idx_hconv_msg_state"),
        ]


class HostedHarnessBuilderTurnUsage(BaseModel):
    """What a builder chat turn after a build spent, and what it billed.

    Such a turn runs in a chat sandbox of its own, outside any attempt, so no attempt's
    ledger covers it. One row per command: a replayed ending finds the row and bills nothing
    new. ``report`` is frozen once written, and None when the turn could not be priced or
    the gateway meters it under the lease's scoped authoring key.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob,
        on_delete=models.CASCADE,
        related_name="builder_turn_usages",
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    command_message = models.OneToOneField(
        HostedHarnessConversationMessage,
        on_delete=models.CASCADE,
        related_name="builder_turn_usage",
    )
    outcome = models.CharField(max_length=16, default="")
    # The turn's usage as the guest reported it: tokens, USD, unpriced turns and its models.
    usage = models.JSONField(default=dict)
    report = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = "simulate_hosted_harness_builder_turn_usage"
        indexes = [models.Index(fields=["job"], name="idx_hbturn_job")]


class HostedHarnessConversationEvent(BaseModel):
    event_id = models.CharField(primary_key=True, max_length=128)
    conversation = models.ForeignKey(
        HostedHarnessConversation,
        on_delete=models.CASCADE,
        related_name="events",
    )
    sequence = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=64)
    message_id = models.UUIDField(null=True, blank=True)
    stage = models.CharField(max_length=32, default="")
    invocation_id = models.CharField(max_length=255, null=True, blank=True)
    function_call_id = models.CharField(max_length=255, null=True, blank=True)
    payload = models.JSONField(default=dict)
    digest = models.CharField(max_length=71)
    emitted_at = models.DateTimeField()

    class Meta:
        db_table = "simulate_hosted_harness_conversation_event"
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "sequence"],
                name="uniq_hconv_event_sequence",
            )
        ]
        indexes = [
            models.Index(
                fields=["conversation", "sequence"], name="idx_hconv_evt_sequence"
            )
        ]


class HostedHarnessConversationTranscript(BaseModel):
    conversation = models.ForeignKey(
        HostedHarnessConversation,
        on_delete=models.CASCADE,
        related_name="provider_transcripts",
    )
    project_key = models.CharField(max_length=255)
    provider_session_id = models.CharField(max_length=255)
    subpath = models.CharField(max_length=512, default="")
    entries = models.JSONField(default=list)

    class Meta:
        db_table = "simulate_hosted_harness_conversation_transcript"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "conversation",
                    "project_key",
                    "provider_session_id",
                    "subpath",
                ],
                name="uniq_hconv_transcript_key",
            )
        ]
        indexes = [
            models.Index(
                fields=["conversation", "provider_session_id"],
                name="idx_hconv_transcript_session",
            )
        ]


class HostedHarnessConversationLease(BaseModel):
    class State(models.TextChoices):
        STARTING = "starting", "Starting"
        ACTIVE = "active", "Active"
        DRAINING = "draining", "Draining"
        EXPIRED = "expired", "Expired"
        RELEASED = "released", "Released"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.OneToOneField(
        HostedHarnessConversation,
        on_delete=models.CASCADE,
        related_name="lease",
    )
    attempt = models.ForeignKey(
        HostedHarnessAttempt,
        on_delete=models.SET_NULL,
        related_name="conversation_leases",
        null=True,
        blank=True,
    )
    control_only = models.BooleanField(default=False)
    # The agent version whose source this lease's sandbox holds.
    agent_version = models.ForeignKey(
        "simulate.AgentVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    provider_ref = models.CharField(max_length=255)
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.STARTING
    )
    token_hash = models.CharField(max_length=64)
    fence_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    command_watermark = models.PositiveBigIntegerField(default=0)
    event_watermark = models.PositiveBigIntegerField(default=0)
    snapshot_name = models.CharField(max_length=255, default="")
    snapshot_digest = models.CharField(max_length=71, default="")

    class Meta:
        db_table = "simulate_hosted_harness_conversation_lease"
        indexes = [
            models.Index(fields=["state", "expires_at"], name="idx_hconv_lease_exp")
        ]


class RunStopRecord(BaseModel):
    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        CONFIRMED = "confirmed", "Confirmed"
        UNCONFIRMED = "unconfirmed", "Unconfirmed"
        CLEANUP_FAILED = "cleanup_failed", "Cleanup failed"

    class Kind(models.TextChoices):
        SANDBOX = "sandbox", "Sandbox"
        PROVIDER = "provider", "Provider"
        ENDPOINT = "endpoint", "Endpoint"

    class UncheckedReason(models.TextChoices):
        NO_KEY = "no_key", "No provider key"
        KEY_REJECTED = "key_rejected", "Provider rejected key"
        NO_TARGET = "no_target", "No provider agent ID"
        NO_CALLS = "no_calls", "No provider calls listed"
        TOO_MANY_CALLS = "too_many_calls", "More calls than one page"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(
        HostedHarnessJob,
        on_delete=models.CASCADE,
        related_name="stop_records",
    )
    stop_number = models.PositiveIntegerField(default=1)
    attempt_number = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.REQUESTED,
    )
    kind = models.CharField(
        max_length=16,
        choices=Kind.choices,
    )
    provider = models.CharField(max_length=64, null=True, blank=True)
    requested_at = models.DateTimeField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.CharField(
        max_length=32,
        choices=HostedHarnessJob.CancelConfirmation.choices,
        blank=True,
        default="",
    )
    reason = models.CharField(
        max_length=32,
        choices=UncheckedReason.choices,
        null=True,
        blank=True,
    )
    cancel_reason = models.CharField(max_length=32, null=True, blank=True)
    check_window_minutes = models.PositiveSmallIntegerField()
    cleanup_grace_minutes = models.PositiveSmallIntegerField()

    class Meta:
        db_table = "simulate_run_stop_record"
        ordering = ["-requested_at", "-stop_number", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["job", "stop_number"],
                name="uniq_run_stop_job_number",
            )
        ]
        indexes = [
            models.Index(
                fields=["job", "-requested_at", "-stop_number"],
                name="idx_run_stop_job_requested",
            )
        ]
